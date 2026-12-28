> **Для AI-ассистентов:** Перед началом работы обязательно прочитай файл `.ai/session_state.md`. 
> Главное правило: ИИ запрещено создавать файлы или выполнять bash-команды. Пользователь пишет код только сам.


# Enterprise DevOps Infrastructure Lab

Этот проект — практическая реализация инфраструктуры (от локального сетапа до облачного K3s) с соблюдением стандартов немецкого Enterprise рынка.

## 🌟 Ключевые архитектурные решения (German Market Standards)
1. **Conventional Commits**: Строгая стандартизация коммитов (feat, fix, chore) для автоматической генерации changelog-ов.
2. **Pre-commit Automation**: Использование `pre-commit` хуков (форматирование Terraform, проверка YAML, поиск утекших секретов) перед каждым коммитом, чтобы гарантировать чистоту кода.
3. **Dual CI/CD Strategy (GitHub + GitLab)**: 
   * Проект хостится на **GitHub** для максимальной видимости рекрутерам.
   * CI/CD пайплайны реализованы **и в GitHub Actions, и в GitLab CI**, чтобы продемонстрировать готовность к суровым Enterprise-реалиям (где GitLab Self-Hosted — абсолютный стандарт).
4. **Zero-Budget Cloud**: Использование бесплатных ресурсов GCP (e2-micro) с жесткой оптимизацией памяти (SWAP) и автоматическим скалированием на Oracle ARM (когда будет пойман инстанс).

## 🏗️ Terraform Modules

Reusable modules under `terraform/modules/`:

| Module | Purpose |
|--------|---------|
| `k3s_network` | VPC, subnet, firewall rules for K3s cluster |
| `k3s_node`   | Compute instance with K3s server/agent setup |

## Этапы развития (Phases)
### Phase 1: Local Foundation & IaC
* Git, Taskfile, Pre-commit hooks
* Modular Terraform (`terraform/modules/`) для провижининга GCP e2-micro
* Zero-touch auth: Использование Service Account JSON ключей (`.secrets/`) вместо ручного `gcloud auth` в браузере (Enterprise best practice).

### Phase 2: Configuration & Optimization
* Ansible для базовой настройки (SWAP, security)
* Деплой Oracle Catcher в фон

### Phase 3: Local Kubernetes (Sandbox)
* Minikube, Helm, ArgoCD (GitOps) локально

### Phase 4: Lightweight Cloud Cluster (K3s)
* K3s (Diet Mode - без Traefik и метрик) через Ansible

### Phase 5: Enterprise Stack
* ArgoCD (Cloud), Prometheus Agent, Loki + Promtail
# oracle-catcher

## Oracle Catcher

Один запуск проверяет возможность создать одну VM `VM.Standard.A1.Flex` в домашнем регионе. Используйте один планировщик на аккаунт. У GitHub и systemd раздельная история, поэтому перед переключением остановите прежний процесс и дождитесь завершения активного задания.

1. Задайте стандартные для проекта `ORACLE_USER_OCID`, `ORACLE_TENANCY_OCID`, `ORACLE_FINGERPRINT`, `ORACLE_API_KEY` (PEM), `ORACLE_REGION`, `ORACLE_AVAILABILITY_DOMAINS` (имена через запятую), `ORACLE_IMAGE_ID`, `ORACLE_SHAPE`, `ORACLE_SUBNET_OCID`, `ORACLE_SSH_PUBLIC_KEY` и стабильное `ORACLE_INSTANCE_DISPLAY_NAME`. Сохраните соответствующий приватный SSH-ключ у себя. Для входа в VM нужен именно он.
2. Укажите совместимый с ARM бесплатный платформенный образ Canonical Ubuntu или Oracle Linux, публичную подсеть и разрешённые зоны. Проверьте правила сетевого доступа. Нужны права просмотра регионов, отсеков, VM, подсети, образа и томов, а также создания отчётов о мощности. Для запуска нужны права на создание VM и подключение ресурсов.
3. Проверьте `ORACLE_OCPUS` и `ORACLE_MEMORY_GB`. По умолчанию запрашиваются 2 OCPU и 12 ГБ. Допускается одна меньшая VM с 1 OCPU и максимум 6 ГБ. После её создания поиск заканчивается. При необходимости задайте 1 OCPU сразу.
4. Для уведомлений через Gmail задайте все три секрета `EMAIL_FROM`, `EMAIL_TO`, `EMAIL_APP_PASSWORD`. Письма отправляются только в режиме `run` при приёме заявки, подтверждении работы или остановке для проверки. Ключи и IP в письма и журнал не попадают.

### GitHub Actions

- В ветке `main` выберите **Actions → Oracle Catcher → Run workflow → check**. Запросит данные OCI и отчёты, без создания VM. Если кэш потерян, сначала сверьте VM и ограничения в консоли и повторите проверку.
- Для периодической работы задайте переменную репозитория **Settings → Secrets and variables → Actions → Variables → ORACLE_AUTO_LAUNCH** равной `true`. Расписание — 17-я минута каждого часа UTC. GitHub может задержать запуск. Чтобы остановить расписание, уберите переменную. Ручной `run` разрешает одну попытку создания независимо от расписания.
- Между проверками выдерживается минимум час, включая ручные запуски. Кэш содержит только служебные флаги, счётчики и время. Вкладка Summary показывает результат. `NO_CAPACITY` и `COOLDOWN` означают ожидание. `LAUNCH_ACCEPTED` означает, что Oracle принял запрос. Подтверждение — `RUNNING` при следующей проверке. После подтверждения запросы к OCI прекращаются.
- При HTTP 429 учитывается `Retry-After`. При последовательных временных сбоях паузы растут до 2, 4 и 8 часов. Третий сбой, отказ в доступе, неясный результат создания, превышение лимита или ошибка конфигурации требуют проверки. В режиме `resume` после паузы сбрасывается остановка и выполняется только проверка. До сброса убедитесь в консоли, что нет уже запущенной или создаваемой VM.

### Ansible и локальная проверка

Плейбук `ansible/playbooks/03_oracle_catcher.yml` использует группу `oracle_catcher` с одним узлом Ubuntu. Установите ключ отдельно в `ansible/roles/oracle_catcher/files/oracle_api_key.pem`, секреты — через Ansible Vault. Плейбук отключает прежний постоянный сервис. По умолчанию таймер выключен. Для проверки запустите `sudo systemctl start oracle_catcher.service` с `oracle_catcher_auto_launch: false`. После проверки задайте `oracle_catcher_auto_launch: true` и повторно примените плейбук, только если планировщик GitHub выключен. Журнал доступен через `journalctl -u oracle_catcher.service`. Для почты используйте отдельный файл `/opt/oracle_catcher/.env` с правами 0600. Состояние хранится в `/var/lib/oracle-catcher/state.json`.

Проверка из корня проекта в виртуальном окружении Python 3.10+ под Linux:

```bash
python -m pip install -r requirements.txt
python -m unittest discover -s tests -b
```

Тесты подменяют сеть и SMTP. Для локального запуска с настроенными переменными используйте `python scripts/oracle_catcher_gh.py --mode check`. Доступны режимы `run` и `resume`, параметр `--state` задаёт файл состояния.

### Ограничения

[Отчёт OCI](https://docs.oracle.com/en-us/iaas/tools/oci-cli/latest/oci_cli_docs/cmdref/compute/compute-capacity-report.html) показывает наличие мощности на момент проверки. Пока выполняется запрос, место может исчезнуть. После явного отказа из-за нехватки мощности на следующем цикле приоритет получит другой доступный размер. Без положительного отчёта создания нет.

Скрипт учитывает видимые нетерминированные A1, включая остановленные, загрузочные и блочные тома домашнего региона, резервирует в расчёте 50 ГБ для загрузочного диска. Пределы — 2 OCPU, 12 ГБ RAM и 200 ГБ дисков. Для небольшой лаборатории проверяется до десяти отсеков с корневым включительно и до десяти страниц на список. При превышении этих границ скрипт останавливается. Убедитесь в полном доступе к инвентарю. Программа не учитывает историю помесячного потребления, расходы других регионов или сторонние лицензии. Проверьте [условия Always Free](https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm) и квоты аккаунта до запуска. Гарантий бесплатности или отсутствия ограничений со стороны провайдера нет.
