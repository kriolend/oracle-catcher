"""One bounded OCI Always Free check, shared by Actions and systemd."""

import argparse
import fcntl
import json
import os
import smtplib
import ssl
import time
import uuid
from dataclasses import asdict, dataclass
from email.message import EmailMessage
from email.utils import parsedate_to_datetime
from pathlib import Path

import oci
from oci.core import models

SHAPE = "VM.Standard.A1.Flex"
BOOT_GB = 50
HOUR = 3600
TAG = "oracle-catcher"
NO_RETRY = oci.retry.NoneRetryStrategy()


class Stop(Exception):
    """Only fixed, non-sensitive diagnostic codes may be used here."""


@dataclass(frozen=True)
class Config:
    tenancy: str
    region: str
    domains: tuple
    image: str
    subnet: str
    name: str
    ssh_key: str
    cpus: int
    memory: int

    @classmethod
    def load(cls, env):
        def required(key):
            value = env.get("ORACLE_" + key, "").strip()
            if not value:
                raise Stop("MISSING_" + key)
            return value

        if required("SHAPE") != SHAPE:
            raise Stop("A1_ONLY")
        domains = tuple(
            dict.fromkeys(
                d.strip() for d in required("AVAILABILITY_DOMAINS").split(",") if d.strip()
            )
        )
        if not 1 <= len(domains) <= 3:
            raise Stop("CHECK_DOMAINS")
        cpus = int(env.get("ORACLE_OCPUS") or 2)
        memory = int(env.get("ORACLE_MEMORY_GB") or 6 * cpus)
        if cpus not in (1, 2) or not cpus <= memory <= 12:
            raise Stop("CHECK_FREE_SIZE")
        ssh = required("SSH_PUBLIC_KEY")
        if (
            not ssh.startswith(("ssh-rsa ", "ssh-ed25519 ", "ecdsa-sha2-"))
            or len(ssh.splitlines()) != 1
        ):
            raise Stop("CHECK_SSH_PUBLIC_KEY")
        return cls(
            required("TENANCY_OCID"),
            required("REGION"),
            domains,
            required("IMAGE_ID"),
            required("SUBNET_OCID"),
            required("INSTANCE_DISPLAY_NAME"),
            ssh,
            cpus,
            memory,
        )


@dataclass
class State:
    next_at: int = 0
    turn: int = 0
    failures: int = 0
    hold: str = ""
    pending: bool = False
    done: bool = False
    prefer_small: bool = False


def save(path, state):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(asdict(state)), encoding="utf-8")
    tmp.replace(path)


def clients(cfg, env):
    auth = {
        "user": env["ORACLE_USER_OCID"].strip(),
        "tenancy": cfg.tenancy,
        "fingerprint": env["ORACLE_FINGERPRINT"].strip(),
        "region": cfg.region,
    }
    if env.get("ORACLE_API_KEY"):
        auth["key_content"] = env["ORACLE_API_KEY"].replace("\\n", "\n")
    else:
        auth["key_file"] = env["ORACLE_API_KEY_FILE"]
    oci.config.validate_config(auth)
    opts = {"retry_strategy": NO_RETRY, "timeout": (5, 20)}
    return Cloud(
        oci.identity.IdentityClient(auth, **opts),
        oci.core.ComputeClient(auth, **opts),
        oci.core.VirtualNetworkClient(auth, **opts),
        oci.core.BlockstorageClient(auth, **opts),
    )


def records(method, **params):
    # A partial list must never be treated as evidence of available quota.
    for _ in range(10):
        page = method(**params)
        yield from page.data
        if not page.has_next_page:
            return
        params["page"] = page.next_page
    raise Stop("TOO_MANY_PAGES")


@dataclass
class Cloud:
    identity: object
    compute: object
    network: object
    block: object

    def compartments(self, cfg):
        regions = records(self.identity.list_region_subscriptions, tenancy_id=cfg.tenancy)
        if not any(r.is_home_region and r.region_name == cfg.region for r in regions):
            raise Stop("NOT_HOME_REGION")
        subs = records(
            self.identity.list_compartments,
            compartment_id=cfg.tenancy,
            compartment_id_in_subtree=True,
            access_level="ANY",
        )
        ids = [cfg.tenancy]
        for c in subs:
            if c.lifecycle_state not in ("ACTIVE", "DELETED"):
                raise Stop("CHECK_COMPARTMENT_STATE")
            if c.lifecycle_state == "ACTIVE":
                ids.append(c.id)
            if len(ids) > 10:
                raise Stop("CHECK_COMPARTMENT_SCOPE")
        return ids

    def inventory(self, cfg, ids):
        cpus = memory = 0
        target = None
        for cid in ids:
            for vm in records(self.compute.list_instances, compartment_id=cid):
                if vm.lifecycle_state == "TERMINATED":
                    continue
                if not vm.shape or not vm.lifecycle_state:
                    raise Stop("INCOMPLETE_INVENTORY")
                if cid == cfg.tenancy and (
                    (vm.freeform_tags or {}).get(TAG) == cfg.name
                    or vm.display_name in (cfg.name, cfg.name + "-2C-12G", cfg.name + "-1C-6G")
                ):
                    if target or vm.shape != SHAPE:
                        raise Stop("CHECK_TARGET_IDENTITY")
                    target = vm.lifecycle_state
                if vm.shape == SHAPE:
                    shape = vm.shape_config
                    if not shape or not shape.ocpus or not shape.memory_in_gbs:
                        raise Stop("UNKNOWN_A1_USAGE")
                    cpus += shape.ocpus
                    memory += shape.memory_in_gbs
        return target, cpus, memory

    def domains(self, cfg):
        subnet = self.network.get_subnet(cfg.subnet).data
        if (
            subnet.lifecycle_state != "AVAILABLE"
            or subnet.prohibit_public_ip_on_vnic
            or subnet.prohibit_internet_ingress
        ):
            raise Stop("CHECK_PUBLIC_SUBNET")
        known = {
            x.name
            for x in records(self.identity.list_availability_domains, compartment_id=cfg.tenancy)
        }
        if not set(cfg.domains) <= known:
            raise Stop("CHECK_DOMAINS")
        allowed = [d for d in cfg.domains if subnet.availability_domain in (None, d)]
        if not allowed:
            raise Stop("SUBNET_DOMAIN_MISMATCH")
        return allowed

    def check_disk(self, cfg, ids):
        image = self.compute.get_image(cfg.image).data
        if (
            image.lifecycle_state != "AVAILABLE"
            or image.compartment_id
            or image.operating_system not in ("Canonical Ubuntu", "Oracle Linux")
            or not image.size_in_mbs
            or image.size_in_mbs > BOOT_GB * 1024
        ):
            raise Stop("CHECK_PLATFORM_IMAGE")
        used = 0
        for cid in ids:
            for method in (self.block.list_boot_volumes, self.block.list_volumes):
                for disk in records(method, compartment_id=cid):
                    if disk.lifecycle_state != "TERMINATED":
                        if not disk.size_in_gbs:
                            raise Stop("UNKNOWN_DISK_USAGE")
                        used += disk.size_in_gbs
        if used + BOOT_GB > 200:
            raise Stop("DISK_LIMIT")

    def capacity(self, cfg, domain, sizes):
        request = models.CreateComputeCapacityReportDetails(
            compartment_id=cfg.tenancy,
            availability_domain=domain,
            shape_availabilities=[
                models.CreateCapacityReportShapeAvailabilityDetails(
                    instance_shape=SHAPE,
                    instance_shape_config=models.CapacityReportInstanceShapeConfig(
                        ocpus=cpu, memory_in_gbs=mem
                    ),
                )
                for cpu, mem in sizes
            ],
        )
        report = self.compute.create_compute_capacity_report(request).data
        if (
            report.availability_domain != domain
            or report.compartment_id != cfg.tenancy
            or not report.shape_availabilities
        ):
            raise Stop("INVALID_CAPACITY_REPORT")
        if all(
            r.availability_status == "HARDWARE_NOT_SUPPORTED" for r in report.shape_availabilities
        ):
            return None
        free = set()
        for row in report.shape_availabilities:
            if row.instance_shape != SHAPE:
                raise Stop("INVALID_CAPACITY_REPORT")
            if row.availability_status == "AVAILABLE":
                if not row.instance_shape_config:
                    raise Stop("UNSPECIFIED_CAPACITY")
                shape = row.instance_shape_config
                if row.available_count is None or row.available_count > 0:
                    free.add((shape.ocpus, shape.memory_in_gbs))
            elif row.availability_status not in ("OUT_OF_HOST_CAPACITY", "HARDWARE_NOT_SUPPORTED"):
                raise Stop("UNKNOWN_CAPACITY")
        return free

    def launch(self, cfg, domain, size):
        cpu, mem = size
        details = models.LaunchInstanceDetails(
            display_name=f"{cfg.name}-{cpu}C-{mem}G",
            freeform_tags={TAG: cfg.name},
            compartment_id=cfg.tenancy,
            availability_domain=domain,
            shape=SHAPE,
            shape_config=models.LaunchInstanceShapeConfigDetails(ocpus=cpu, memory_in_gbs=mem),
            source_details=models.InstanceSourceViaImageDetails(
                source_type="image", image_id=cfg.image, boot_volume_size_in_gbs=BOOT_GB
            ),
            create_vnic_details=models.CreateVnicDetails(
                subnet_id=cfg.subnet, assign_public_ip=True
            ),
            metadata={"ssh_authorized_keys": cfg.ssh_key},
        )
        return self.compute.launch_instance(
            details, opc_retry_token=uuid.uuid4().hex, retry_strategy=NO_RETRY
        ).data


def choices(cfg, cpu, memory):
    sizes = [(cfg.cpus, cfg.memory)]
    if cfg.cpus == 2:
        sizes.append((1, min(6, cfg.memory)))
    return [(c, m) for c, m in sizes if cpu + c <= 2 and memory + m <= 12]


def scan(cloud, cfg, state, path, create):
    ids = cloud.compartments(cfg)
    target, cpu, memory = cloud.inventory(cfg, ids)
    if target:
        if target == "RUNNING":
            state.done = True
            state.pending = False
            return "RUNNING"
        if target in ("PROVISIONING", "STARTING"):
            state.pending = True
            return "PROVISIONING"
        raise Stop("EXISTING_VM_REVIEW")
    if state.pending:
        raise Stop("UNCONFIRMED_LAUNCH")
    sizes = choices(cfg, cpu, memory)
    if state.prefer_small:
        sizes.reverse()
    if not sizes:
        raise Stop("A1_BUDGET_EXHAUSTED")
    domains = cloud.domains(cfg)
    offset = state.turn % len(domains)
    state.turn += 1
    # Prefer the requested size anywhere, then the smaller profile.
    candidates = {}
    supported = False
    for domain in domains[offset:] + domains[:offset]:
        free = cloud.capacity(cfg, domain, sizes)
        if free is None:
            continue
        supported = True
        for size in sizes:
            if size in free:
                candidates.setdefault(size, domain)
        if sizes[0] in candidates:
            break
    if not supported:
        raise Stop("UNSUPPORTED_IN_ALL_DOMAINS")
    if not candidates:
        return "NO_CAPACITY"
    size = next(s for s in sizes if s in candidates)
    cloud.check_disk(cfg, ids)
    if not create:
        return f"CHECK_ONLY_{size[0]}CPU_{size[1]}GB"
    # Check again immediately before requesting a VM. Never submit twice on uncertainty.
    target, cpu, memory = cloud.inventory(cfg, ids)
    if target or size not in choices(cfg, cpu, memory):
        return "INVENTORY_CHANGED"
    state.pending = True
    # After an explicit capacity race, prefer the other profile next cycle.
    state.prefer_small = size[0] == 2
    save(path, state)
    vm = cloud.launch(cfg, candidates[size], size)
    if not vm.id:
        raise Stop("UNCONFIRMED_LAUNCH")
    return "LAUNCH_ACCEPTED"


def retry_after(headers, now):
    value = next(
        (str(v).strip() for k, v in (headers or {}).items() if k.lower() == "retry-after"), ""
    )
    if value.isdigit():
        return int(value)
    try:
        return max(0, int(parsedate_to_datetime(value).timestamp()) - now)
    except (TypeError, ValueError, OverflowError):
        return 0


def notify(env, result):
    sender = env.get("EMAIL_FROM")
    recipient = env.get("EMAIL_TO")
    password = env.get("EMAIL_APP_PASSWORD")
    if not all((sender, recipient, password)):
        return
    try:
        mail = EmailMessage()
        mail["Subject"] = f"Oracle Catcher: {result}"
        mail["From"] = sender
        mail["To"] = recipient
        mail.set_content(
            f"Status: {result}\nReview Compute > Instances in https://cloud.oracle.com/"
        )
        with smtplib.SMTP_SSL(
            "smtp.gmail.com", 465, timeout=15, context=ssl.create_default_context()
        ) as smtp:
            smtp.login(sender, password)
            smtp.send_message(mail)
    except (OSError, ValueError, smtplib.SMTPException):
        print("EMAIL_DELIVERY_FAILED")


def run(path, mode, env, now, factory=clients):
    state = State(**json.loads(path.read_text())) if path.exists() else State()
    if state.next_at > now:
        return "COOLDOWN", 0
    if mode == "resume":
        # Explicit review by the operator. Resume performs a read-only check.
        state = State(turn=state.turn)
    if state.hold:
        print("Review the last failed check before using resume.")
        return "PAUSED_FOR_REVIEW", 1
    if state.done:
        return "ALREADY_CONFIRMED", 0

    started = time.monotonic()
    state.next_at = now + HOUR
    save(path, state)
    was_pending = state.pending
    transient = False
    retry = 0
    try:
        cfg = Config.load(env)
        cloud = factory(cfg, env)
        result = scan(cloud, cfg, state, path, mode == "run")
    except Stop as exc:
        result = state.hold = str(exc)
    except oci.exceptions.ServiceError as exc:
        # Never log the exception body, request URL or headers on a public runner.
        print(f"OCI HTTP {exc.status}")
        launched = state.pending and not was_pending
        if exc.status == 429:
            if launched:
                state.pending = False
            transient = True
            retry = retry_after(exc.headers, now)
            result = "RATE_LIMITED"
        elif launched and exc.status == 500 and "out of host capacity" in str(exc.message).lower():
            state.pending = False
            result = "CAPACITY_CHANGED"
        elif exc.status in (401, 403, 404):
            result = state.hold = "CHECK_ACCESS_OR_RESOURCE"
        elif exc.status in (400, 409, 412, 422):
            result = state.hold = "CHECK_QUOTA_OR_CONFIGURATION"
        elif launched:
            result = "VERIFY_LAUNCH_NEXT_RUN"
        elif 500 <= exc.status < 600:
            result, transient = "OCI_UNAVAILABLE", True
        else:
            result = state.hold = "CHECK_OCI_RESPONSE"
    except (oci.exceptions.RequestException, TimeoutError, ConnectionError):
        result, transient = "NETWORK_ERROR", True
    except Exception:  # noqa: BLE001
        # OCI exceptions can include signed request details. Keep diagnostics categorical.
        result = state.hold = "CHECK_CONFIGURATION_OR_SDK"

    if transient:
        state.failures += 1
        elapsed = int(time.monotonic() - started)
        state.next_at = now + elapsed + max(retry, HOUR * 2 ** min(state.failures, 4))
        print(
            f"Do not retry before {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(state.next_at))}"
        )
        if state.failures >= 3:
            state.hold = "REPEATED_FAILURE"
            result += "_PAUSED"
    else:
        state.failures = 0
    save(path, state)
    if mode == "run" and (state.hold or result in ("LAUNCH_ACCEPTED", "RUNNING")):
        notify(env, result)
    return result, int(bool(state.hold or transient or result == "VERIFY_LAUNCH_NEXT_RUN"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("check", "run", "resume"), default="check")
    default_state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    parser.add_argument("--state", type=Path, default=default_state / "oracle-catcher/state.json")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        args.state.parent.mkdir(parents=True, exist_ok=True)
        with args.state.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result, rc = run(args.state, args.mode, os.environ, int(time.time()))
    except BlockingIOError:
        result, rc = "ALREADY_RUNNING", 0
    except (OSError, TypeError, ValueError, OverflowError):
        result, rc = "CHECK_STATE_FILE", 1
    print(f"Oracle Catcher: {result}")
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
            summary.write(f"### Oracle Catcher — `{result}`\n")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
