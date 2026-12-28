"""Offline OCI contract and scheduler tests. Never use live credentials."""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import Mock, patch

import oci
from oci.core import models

from scripts import oracle_catcher_gh as app


def response(data, page=None):
    return Obj(data=data, next_page=page, has_next_page=page is not None)


def error(status, text="hidden", retry=None):
    headers = {"Retry-After": str(retry)} if retry else {}
    return oci.exceptions.ServiceError(status, "test", headers, text)


def instance(name="other", status="RUNNING", cpu=1, mem=6):
    return models.Instance(
        display_name=name,
        shape=app.SHAPE,
        lifecycle_state=status,
        shape_config=models.InstanceShapeConfig(ocpus=cpu, memory_in_gbs=mem),
    )


class CatcherTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "state.json"
        self.env = {
            "ORACLE_TENANCY_OCID": "root",
            "ORACLE_REGION": "eu-frankfurt-1",
            "ORACLE_AVAILABILITY_DOMAINS": "AD-1,AD-2,AD-3",
            "ORACLE_SHAPE": app.SHAPE,
            "ORACLE_IMAGE_ID": "image",
            "ORACLE_SUBNET_OCID": "subnet",
            "ORACLE_SSH_PUBLIC_KEY": "ssh-rsa placeholder",
            "ORACLE_INSTANCE_DISPLAY_NAME": "test",
        }
        self.identity = Mock(spec=oci.identity.IdentityClient)
        self.compute = Mock(spec=oci.core.ComputeClient)
        self.network = Mock(spec=oci.core.VirtualNetworkClient)
        self.block = Mock(spec=oci.core.BlockstorageClient)
        self.cloud = app.Cloud(self.identity, self.compute, self.network, self.block)
        self.factory = Mock(return_value=self.cloud)
        self.identity.list_region_subscriptions.return_value = response(
            [Obj(is_home_region=True, region_name="eu-frankfurt-1")]
        )
        self.identity.list_compartments.return_value = response([])
        self.identity.list_availability_domains.return_value = response(
            [Obj(name=f"AD-{i}") for i in [1, 2, 3]]
        )
        self.network.get_subnet.return_value = response(
            models.Subnet(lifecycle_state="AVAILABLE", prohibit_public_ip_on_vnic=False)
        )
        self.compute.list_instances.return_value = response([])
        self.compute.get_image.return_value = response(
            models.Image(
                lifecycle_state="AVAILABLE", operating_system="Canonical Ubuntu", size_in_mbs=47694
            )
        )
        self.block.list_boot_volumes.return_value = response([])
        self.block.list_volumes.return_value = response([])
        self.available = set()
        self.compute.create_compute_capacity_report.side_effect = self.report
        self.compute.launch_instance.return_value = response(Obj(id="fake"))
        self.clock = 100000

    def report(self, request):
        domain = request.availability_domain
        rows = []
        for wanted in request.shape_availabilities:
            shape = wanted.instance_shape_config
            free = (domain, shape.ocpus, shape.memory_in_gbs) in self.available
            rows.append(
                models.CapacityReportShapeAvailability(
                    instance_shape=app.SHAPE,
                    instance_shape_config=shape,
                    availability_status="AVAILABLE" if free else "OUT_OF_HOST_CAPACITY",
                    available_count=int(free),
                )
            )
        return response(
            models.ComputeCapacityReport(
                compartment_id="root", availability_domain=domain, shape_availabilities=rows
            )
        )

    def cycle(self, mode="run", after=0):
        self.clock += after
        return app.run(self.path, mode, self.env, self.clock, factory=self.factory)

    def test_preview_does_not_create(self):
        self.available.add(("AD-2", 2, 12))
        self.assertEqual(self.cycle("check"), ("CHECK_ONLY_2CPU_12GB", 0))
        self.compute.launch_instance.assert_not_called()

    def test_no_capacity_rotate_and_minimum_interval(self):
        self.assertEqual(self.cycle(), ("NO_CAPACITY", 0))
        self.assertEqual(self.compute.create_compute_capacity_report.call_count, 3)
        self.assertEqual(self.cycle(after=3599), ("COOLDOWN", 0))
        self.assertEqual(self.factory.call_count, 1)
        self.assertEqual(self.cycle(after=1), ("NO_CAPACITY", 0))
        calls = self.compute.create_compute_capacity_report.call_args_list
        self.assertEqual(
            [x.args[0].availability_domain for x in calls],
            ["AD-1", "AD-2", "AD-3", "AD-2", "AD-3", "AD-1"],
        )
        self.compute.launch_instance.assert_not_called()

    def test_prefer_requested_size_and_stop_after_one_vm(self):
        self.available.update([("AD-1", 1, 6), ("AD-2", 2, 12)])
        self.assertEqual(self.cycle(), ("LAUNCH_ACCEPTED", 0))
        call = self.compute.launch_instance.call_args
        self.assertIsInstance(call.kwargs["retry_strategy"], oci.retry.NoneRetryStrategy)
        self.assertTrue(call.kwargs["opc_retry_token"])
        details = call.args[0]
        self.assertEqual(details.availability_domain, "AD-2")
        self.assertEqual(details.shape_config.ocpus, 2)
        self.assertEqual(details.source_details.boot_volume_size_in_gbs, 50)
        self.assertIsNone(details.fault_domain)
        self.assertNotIn("placeholder", self.path.read_text())
        self.compute.list_instances.return_value = response(
            [instance(details.display_name, "PROVISIONING")]
        )
        self.assertEqual(self.cycle(after=3600), ("PROVISIONING", 0))
        self.compute.list_instances.return_value = response([instance(details.display_name)])
        self.assertEqual(self.cycle(after=3600), ("RUNNING", 0))
        self.assertEqual(self.cycle(after=3600), ("ALREADY_CONFIRMED", 0))
        self.compute.launch_instance.assert_called_once()

    def test_smaller_size_is_used_if_only_one_available(self):
        self.available.add(("AD-3", 1, 6))
        self.assertEqual(self.cycle(), ("LAUNCH_ACCEPTED", 0))
        self.assertEqual(self.compute.launch_instance.call_args.args[0].shape_config.ocpus, 1)
        self.assertEqual(self.cycle(after=3600), ("UNCONFIRMED_LAUNCH", 1))
        self.compute.launch_instance.assert_called_once()

    def test_only_subnet_ad_and_configured_size(self):
        self.env.update(ORACLE_OCPUS="1", ORACLE_MEMORY_GB="4")
        self.network.get_subnet.return_value.data.availability_domain = "AD-2"
        self.available.update([("AD-1", 1, 4), ("AD-2", 1, 4)])
        self.assertEqual(self.cycle(), ("LAUNCH_ACCEPTED", 0))
        self.compute.create_compute_capacity_report.assert_called_once()
        launch = self.compute.launch_instance.call_args.args[0]
        self.assertEqual(
            (launch.availability_domain, launch.shape_config.memory_in_gbs), ("AD-2", 4)
        )

    def test_unavailable_inventory_never_means_empty(self):
        self.compute.list_instances.side_effect = error(403)
        self.assertEqual(self.cycle(), ("CHECK_ACCESS_OR_RESOURCE", 1))
        self.assertEqual(self.cycle(after=3600), ("PAUSED_FOR_REVIEW", 1))
        self.compute.create_compute_capacity_report.assert_not_called()
        self.compute.launch_instance.assert_not_called()

    def test_other_compartments_and_pagination_count_stopped_vm_memory(self):
        self.identity.list_compartments.return_value = response(
            [Obj(id="child", lifecycle_state="ACTIVE")]
        )
        self.compute.list_instances.side_effect = [
            response([instance(status="TERMINATED")]),
            response([], "more"),
            response([instance(status="STOPPED", cpu=1, mem=10)]),
        ]
        self.assertEqual(self.cycle(), ("A1_BUDGET_EXHAUSTED", 1))
        self.compute.list_instances.assert_called_with(compartment_id="child", page="more")
        self.compute.launch_instance.assert_not_called()

    def test_disk_ledger_includes_detached_storage(self):
        self.available.add(("AD-1", 1, 6))
        self.block.list_boot_volumes.return_value = response(
            [Obj(lifecycle_state="AVAILABLE", size_in_gbs=100)]
        )
        self.block.list_volumes.return_value = response(
            [Obj(lifecycle_state="AVAILABLE", size_in_gbs=51)]
        )
        self.assertEqual(self.cycle(), ("DISK_LIMIT", 1))
        self.compute.launch_instance.assert_not_called()

    def test_race_before_launch(self):
        self.available.add(("AD-1", 2, 12))
        self.compute.list_instances.side_effect = [response([]), response([instance()])]
        self.assertEqual(self.cycle(), ("INVENTORY_CHANGED", 0))
        self.compute.launch_instance.assert_not_called()

    def test_protected_scope(self):
        for name, value, reason in [
            ("ORACLE_REGION", "other", "NOT_HOME_REGION"),
            ("ORACLE_SHAPE", "VM.Standard.A2.Flex", "A1_ONLY"),
            ("ORACLE_OCPUS", "4", "CHECK_FREE_SIZE"),
            ("ORACLE_MEMORY_GB", "24", "CHECK_FREE_SIZE"),
            ("ORACLE_AVAILABILITY_DOMAINS", "unknown", "CHECK_DOMAINS"),
        ]:
            with self.subTest(name=name), patch.dict(self.env, {name: value}):
                self.assertEqual(self.cycle("resume", after=3600), (reason, 1))
        self.compute.launch_instance.assert_not_called()

    def test_throttle_stops_immediately_and_pauses(self):
        self.compute.create_compute_capacity_report.side_effect = error(429, retry=10800)
        self.assertEqual(self.cycle(), ("RATE_LIMITED", 1))
        self.compute.create_compute_capacity_report.assert_called_once()
        self.assertEqual(self.cycle("resume", after=10799), ("COOLDOWN", 0))
        self.assertEqual(self.cycle(after=1), ("RATE_LIMITED", 1))
        self.assertEqual(self.cycle(after=4 * 3600), ("RATE_LIMITED_PAUSED", 1))
        self.assertEqual(self.cycle(after=8 * 3600), ("PAUSED_FOR_REVIEW", 1))
        self.assertEqual(self.factory.call_count, 3)
        self.compute.launch_instance.assert_not_called()

    def test_no_second_attempt_when_ad_fills(self):
        self.available.update([("AD-1", 2, 12), ("AD-2", 1, 6)])
        self.compute.launch_instance.side_effect = error(500, "Out of host capacity.")
        self.assertEqual(self.cycle(), ("CAPACITY_CHANGED", 0))
        self.assertFalse(json.loads(self.path.read_text())["pending"])
        self.compute.launch_instance.assert_called_once()

    def test_ambiguous_network_outcome_requires_confirmation(self):
        self.available.add(("AD-1", 2, 12))
        self.compute.launch_instance.side_effect = TimeoutError("do not log credentials")
        self.assertEqual(self.cycle(), ("NETWORK_ERROR", 1))
        self.assertEqual(self.cycle(after=2 * 3600), ("UNCONFIRMED_LAUNCH", 1))
        self.compute.launch_instance.assert_called_once()

    def test_service_limit_stops(self):
        self.available.add(("AD-1", 2, 12))
        self.compute.launch_instance.side_effect = error(400, "service limits were exceeded")
        self.assertEqual(self.cycle(), ("CHECK_QUOTA_OR_CONFIGURATION", 1))
        self.assertEqual(self.cycle(after=3600), ("PAUSED_FOR_REVIEW", 1))
        self.compute.launch_instance.assert_called_once()

    @patch.object(app.smtplib, "SMTP_SSL")
    def test_email_on_acceptance_contains_no_private_values(self, smtp):
        self.env.update(
            EMAIL_FROM="from@example.org",
            EMAIL_TO="to@example.org",
            EMAIL_APP_PASSWORD="sensitive",
            ORACLE_API_KEY="sensitive",
        )
        self.available.add(("AD-1", 2, 12))
        self.assertEqual(self.cycle(), ("LAUNCH_ACCEPTED", 0))
        client = smtp.return_value.__enter__.return_value
        msg = client.send_message.call_args.args[0]
        self.assertIn("LAUNCH_ACCEPTED", msg["Subject"])
        self.assertNotIn("sensitive", str(msg))
        self.assertNotIn("sensitive", self.path.read_text())

    def test_capacity_race_favors_smaller_profile_next_hour(self):
        self.available.update([("AD-1", 2, 12), ("AD-2", 1, 6)])
        self.compute.launch_instance.side_effect = [
            error(500, "Out of host capacity"),
            response(Obj(id="fake")),
        ]
        self.assertEqual(self.cycle(), ("CAPACITY_CHANGED", 0))
        self.assertEqual(self.cycle(after=3600), ("LAUNCH_ACCEPTED", 0))
        details = self.compute.launch_instance.call_args.args[0]
        self.assertEqual((details.shape_config.ocpus, details.availability_domain), (1, "AD-2"))

    def test_launch_throttle_respects_http_date(self):
        self.available.add(("AD-1", 2, 12))
        self.compute.launch_instance.side_effect = error(429, retry="Fri, 02 Jan 1970 12:00:00 GMT")
        self.assertEqual(self.cycle(), ("RATE_LIMITED", 1))
        self.assertEqual(json.loads(self.path.read_text())["next_at"], 129600)
        self.assertEqual(self.cycle(after=20000), ("COOLDOWN", 0))
        self.compute.launch_instance.assert_called_once()

    def test_invalid_capacity_never_triggers_fallback_launch(self):
        self.compute.create_compute_capacity_report.side_effect = None
        self.compute.create_compute_capacity_report.return_value = response(
            models.ComputeCapacityReport(availability_domain="AD-1", shape_availabilities=[])
        )
        self.assertEqual(self.cycle(), ("INVALID_CAPACITY_REPORT", 1))
        self.compute.launch_instance.assert_not_called()

    def test_sdk_error_checks_no_secrets_in_state(self):
        self.compute.list_instances.side_effect = ValueError("private contents")
        self.assertEqual(self.cycle(), ("CHECK_CONFIGURATION_OR_SDK", 1))
        self.assertNotIn("private contents", self.path.read_text())
        self.compute.launch_instance.assert_not_called()

    def test_existing_tagged_instance_and_known_limit(self):
        tagged = instance(name="renamed", status="STOPPED")
        tagged.freeform_tags = {"oracle-catcher": "test"}
        self.compute.list_instances.return_value = response([tagged])
        self.assertEqual(self.cycle(), ("EXISTING_VM_REVIEW", 1))
        self.compute.launch_instance.assert_not_called()

    def test_real_sdk_methods_without_network(self):
        from contextlib import ExitStack

        self.env.update(
            ORACLE_USER_OCID="ocid1.user.oc1..example",
            ORACLE_API_KEY="test-value",
            ORACLE_FINGERPRINT="00:" * 15 + "00",
            ORACLE_TENANCY_OCID="ocid1.tenancy.oc1..example",
        )
        cfg = app.Config.load(self.env)
        with ExitStack() as stack:
            for cls in (
                oci.identity.IdentityClient,
                oci.core.ComputeClient,
                oci.core.BlockstorageClient,
                oci.core.VirtualNetworkClient,
            ):
                stack.enter_context(patch(cls.__module__ + ".Signer"))
            dispatch = stack.enter_context(patch.object(oci.base_client.BaseClient, "call_api"))
            cloud = app.clients(cfg, self.env)
            self.assertIsInstance(cloud.compute.retry_strategy, oci.retry.NoneRetryStrategy)
            dispatch.side_effect = [
                self.identity.list_region_subscriptions.return_value,
                response([]),
                response([]),
                self.network.get_subnet.return_value,
                self.identity.list_availability_domains.return_value,
                self.compute.get_image.return_value,
                response([]),
                response([]),
                response(
                    Obj(
                        compartment_id=cfg.tenancy,
                        availability_domain="AD-1",
                        shape_availabilities=[
                            Obj(
                                instance_shape=app.SHAPE, availability_status="OUT_OF_HOST_CAPACITY"
                            )
                        ],
                    )
                ),
                response(Obj(id="fake")),
            ]
            ids = cloud.compartments(cfg)
            self.assertEqual(cloud.inventory(cfg, ids), (None, 0, 0))
            self.assertEqual(cloud.domains(cfg), ["AD-1", "AD-2", "AD-3"])
            cloud.check_disk(cfg, ids)
            self.assertEqual(cloud.capacity(cfg, "AD-1", [(2, 12), (1, 6)]), set())
            self.assertEqual(cloud.launch(cfg, "AD-1", (1, 6)).id, "fake")
            self.assertEqual(dispatch.call_count, 10)

    def test_domain_not_supported_pauses_after_checking_every_zone(self):
        def unsupported(request):
            report = self.report(request)
            for row in report.data.shape_availabilities:
                row.availability_status = "HARDWARE_NOT_SUPPORTED"
            return report

        self.compute.create_compute_capacity_report.side_effect = unsupported
        self.assertEqual(self.cycle(), ("UNSUPPORTED_IN_ALL_DOMAINS", 1))
        self.assertEqual(self.compute.create_compute_capacity_report.call_count, 3)
        self.compute.launch_instance.assert_not_called()

    def test_missing_inventory_information_fails_closed(self):
        self.compute.list_instances.return_value = response([models.Instance()])
        self.assertEqual(self.cycle(), ("INCOMPLETE_INVENTORY", 1))
        self.compute.launch_instance.assert_not_called()

    def test_wrong_image_does_not_launch(self):
        self.available.add(("AD-1", 2, 12))
        self.compute.get_image.return_value.data.compartment_id = "custom"
        self.assertEqual(self.cycle(), ("CHECK_PLATFORM_IMAGE", 1))
        self.compute.launch_instance.assert_not_called()

    def test_resume_only_previews_after_error(self):
        self.compute.list_instances.side_effect = error(401)
        self.assertEqual(self.cycle(), ("CHECK_ACCESS_OR_RESOURCE", 1))
        self.compute.list_instances.side_effect = None
        self.available.add(("AD-2", 2, 12))
        self.assertEqual(self.cycle("resume", after=3600), ("CHECK_ONLY_2CPU_12GB", 0))
        self.compute.launch_instance.assert_not_called()
