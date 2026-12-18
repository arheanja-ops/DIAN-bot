# DIAN Bot — Estado actual, lecciones y guía de redespliegue

Documento de cierre. Sirve para (1) entender por qué el bot dejó de ser útil,
(2) reconstruirlo desde cero (AWS, Telegram, GitHub) y (3) reutilizar lo
aprendido en un futuro bot DIAN integrado a TaxOps-11.

Complementa `docs/DOCUMENTACION-COMPLETA.md` (diseño) e `infra/README.md`
(infra y CI/CD). Donde difieran, manda este documento: los otros mencionan la
cuenta AWS anterior (`786567028012`) y un lock en DynamoDB que ya no se usan.

## 1. Estado: por qué el bot dejó de funcionar

- **Qué hacía**: cada 5 min (L-V 7:00–17:00 Bogotá) abría
  `https://agendamiento.dian.gov.co/` con Playwright, leía los trámites con cupo
  de *Devoluciones* y avisaba por Telegram. Ver la historia de 8 citas en los
  minutos :00–:10 de cada hora.
- **Qué pasó**: el sitio quedó detrás de **Azure Front Door con WAF**. Cualquier
  petición automatizada recibe `HTTP 403` con el cuerpo
  `Solicitud bloqueada por controles de seguridad.` y la cabecera
  `x-azure-ref`. En navegador, el usuario ve un puzzle de verificación.
- **Evidencia** (verificada el 17-dic-2026): el 403 se reproduce con `curl`
  desde una IP residencial y con User-Agent de navegador; los logs de la Lambda
  `dianbot-scraper` muestran rondas de ~230 ms que terminan en
  «DIAN lenta o caída; se salta la ronda» (el precheck trata el 403 como
  lentitud: diagnóstico engañoso). No se determinó la fecha exacta de inicio del
  bloqueo.
- **Decisión**: no se evade el puzzle. Es un control de acceso deliberado de la
  DIAN; resolverlo o ocultar la automatización no es una vía aceptable ni
  estable. Por tanto, el monitoreo automático de citas de devolución **no es
  viable** con este diseño.

### Vías legítimas (sin verificar al cierre)
- Revisar a mano en el horario :00–:10 (donde aparecieron las citas históricas).
- Canales oficiales de agendamiento telefónico: la DIAN publica líneas para
  agendar devoluciones (p. ej. la nacional `01900 5558484`). Confirmar vigencia
  en https://www.dian.gov.co antes de usarlas.
- Preguntar a la DIAN si existe una API o lista de espera oficial. No se sabe si
  existe.

## 2. Arquitectura (resumen)

```
EventBridge Scheduler ─► Lambda dianbot-scraper (imagen Docker arm64, Playwright)
Telegram ─webhook─► API Gateway HTTP ─► misma Lambda (router por tipo de evento)
Lambda ─► SSM Parameter Store (token, chat_id, webhook secret, health)
GitHub Actions ─OIDC─► rol dianbot-github-deploy ─► ECR + Lambda + Terraform
```

Costo operativo observado: ~$0 (free tier; un budget `ai-platform-zero-spend`
avisa ante cualquier gasto real).

### Inventario desplegado al cierre (cuenta `080891698277`, us-east-1)

| Recurso | Nombre |
|---|---|
| Lambda | `dianbot-scraper` (arm64, 3008 MB, 120 s, 2 GB /tmp) |
| ECR | `dianbot-scraper` |
| Schedules | `dianbot-poll`, `dianbot-heartbeat-start`, `dianbot-heartbeat-end` |
| API Gateway HTTP | `dianbot-webhook` |
| SSM | `/dianbot/telegram_bot_token`, `/dianbot/telegram_chat_id`, `/dianbot/telegram_webhook_secret`, `/dianbot/health` |
| IAM | `dianbot-*` (rol Lambda, rol scheduler, `dianbot-github-deploy`) |
| Logs | `/aws/lambda/dianbot-scraper` (14 días) |
| State Terraform | S3 `dianbot-tfstate-080891698277`, key `dian-bot/terraform.tfstate`, lock por archivo en S3 (`use_lockfile`) |
| **Compartidos (no son del bot)** | proveedor OIDC de GitHub, budget `ai-platform-zero-spend` — ambos están declarados en el Terraform del bot |

GitHub (`arheanja-ops/DIAN-bot`): secrets `AWS_DEPLOY_ROLE_ARN`,
`AWS_INFRA_ROLE_ARN`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`; environments
`production` e `infra-apply` (con revisores).

## 3. Lecciones técnicas (reutilizables)

1. **Lambda + Chromium**: usar `--single-process --disable-gpu
   --disable-dev-shm-usage`, `HOME=/tmp`, `XDG_CACHE_HOME=/tmp`, y `/tmp` de
   2 GB (con 512 MB da ENOSPC).
2. **Cuelgues de Chromium**: ni el timeout de Playwright ni `asyncio.wait_for`
   cortan un transporte CDP muerto. El scrape corre en un proceso hijo
   (`fork`) que el padre mata al vencer el presupuesto.
3. **IPC en Lambda**: `multiprocessing.Queue` falla (no hay `/dev/shm`); el
   resultado se pasa por archivo en `/tmp`.
4. **Contenedor envenenado (pendiente)**: `terminate()/kill()` solo matan al
   hijo de Python; el Chromium nieto queda huérfano, la memoria sube a ~2,7 GB
   y las rondas siguientes fallan con `ERR_INSUFFICIENT_RESOURCES`. Arreglo
   propuesto, no implementado: `os.setsid()` en el hijo y `os.killpg(pid,
   SIGKILL)` en el padre, con un test que lance un nieto dormilón.
5. **Precheck HTTP** barato antes de abrir navegador, pero debe distinguir
   *lento* de *bloqueado (403/WAF)*; si no, el diagnóstico miente.
6. **Alerta de salud** (`/dianbot/health`): avisa tras ~2 h sin consultas
   exitosas.
7. **OIDC**: el `sub` de GitHub incluye IDs numéricos de org y repo; se usan
   comodines. Si el proveedor OIDC ya existe en la cuenta, importarlo; no
   crearlo dos veces.
8. **Imagen para Lambda**: `docker buildx --provenance=false` (manifiesto
   Docker v2, no OCI). Build arm64 vía QEMU en Actions.

## 4. Redespliegue desde cero

Requisitos: cuenta AWS, `aws` con SSO, Terraform ≥ 1.6, Docker con buildx,
`gh`, Python 3.12 (para tests locales).

> Los pasos 4–6 no se ejecutaron de nuevo al escribir esta guía; se derivan del
> Terraform y de los workflows del repo. Verificarlos en el primer intento.

### 4.1 Telegram
Detalle completo de la implementación en [`TELEGRAM.md`](TELEGRAM.md). Resumen:
1. En Telegram, hablar con `@BotFather` → `/newbot` → guardar el **token**.
2. Escribirle un mensaje al bot nuevo y obtener el `chat_id` con
   `https://api.telegram.org/bot<TOKEN>/getUpdates` (campo `message.chat.id`).
3. Generar un secreto de webhook: `openssl rand -hex 32`.
4. Si el token se filtró (p. ej. en un log), revocarlo con `/revoke`.

### 4.2 AWS
1. `aws sso login --profile <perfil>`.
2. Crear el bucket de estado (versionado y cifrado) `dianbot-tfstate-<ACCOUNT_ID>`
   y ajustar `bucket` en `infra/main.tf`.
3. Si la cuenta ya tiene proveedor OIDC de GitHub o un budget con el mismo
   nombre, importarlos (`terraform import`) o quitarlos de `infra/` para no
   duplicar ni destruir recursos compartidos.
4. `cd infra && terraform init`.
5. Crear primero ECR: `terraform apply -target=aws_ecr_repository.scraper`.
6. Construir y publicar la imagen:
   ```bash
   aws ecr get-login-password | docker login --username AWS --password-stdin <ACCOUNT_ID>.dkr.ecr.us-east-1.amazonaws.com
   docker buildx build --platform linux/arm64 --provenance=false \
     -t <ACCOUNT_ID>.dkr.ecr.us-east-1.amazonaws.com/dianbot-scraper:latest --push .
   ```
7. `terraform plan` y revisar; luego `terraform apply`.
8. Cargar los secretos reales (Terraform crea los parámetros con placeholder):
   ```bash
   aws ssm put-parameter --name /dianbot/telegram_bot_token --type SecureString --value "$TOKEN" --overwrite
   aws ssm put-parameter --name /dianbot/telegram_chat_id --type SecureString --value "$CHAT_ID" --overwrite
   aws ssm put-parameter --name /dianbot/telegram_webhook_secret --type SecureString --value "$SECRET" --overwrite
   ```

### 4.3 Webhook de Telegram
```bash
cd infra && terraform output webhook_url
TELEGRAM_BOT_TOKEN=... ./scripts/set-webhook.sh set <WEBHOOK_URL> <SECRET>
./scripts/set-webhook.sh info
```

### 4.4 GitHub
1. Secrets: `AWS_DEPLOY_ROLE_ARN`, `AWS_INFRA_ROLE_ARN` (salidas de Terraform),
   `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`.
2. Environments `production` e `infra-apply` con *required reviewers*.
3. Activar borrado de rama tras merge. Todo cambio entra por PR; el merge a
   `main` despliega (`app.yml`) o aplica infra con aprobación (`infra.yml`).

### 4.5 Verificación
```bash
aws lambda invoke --function-name dianbot-scraper \
  --payload '{"action":"heartbeat","phase":"start"}' --cli-binary-format raw-in-base64-out /dev/stdout
```
Debe llegar «Monitoreo DIAN iniciado» a Telegram. Luego `/ayuda` en el chat y
`aws logs tail /aws/lambda/dianbot-scraper --follow`.

## 5. Base para un futuro bot DIAN + TaxOps-11

Reutilizable casi tal cual: patrón Lambda + EventBridge + API Gateway, secretos
en SSM, OIDC para CI, notificación por Telegram, alerta de salud y la
disciplina de TDD del repo.

Lo que cambia (principios, no un diseño cerrado):
- **No depender de scraping del portal de agendamiento** mientras exista el WAF.
- Preferir **canales oficiales** (servicios web de la DIAN, facturación
  electrónica, correo/radicación) y datos que el propio usuario proporcione.
- Módulos con login fiscal (facturas/XML, RUT, declaraciones) requieren bóveda
  de credenciales y revisión legal; no abordados aquí.
- Integración con TaxOps-11: el bot sería un canal más de notificación sobre la
  API de TaxOps; el contrato y la autenticación están por diseñar.
- Decisión pendiente: cuenta AWS dedicada (ver `docs/AWS-ORG-PLAN.md`) para no
  compartir recursos como el proveedor OIDC.

## 6. Limpieza

La lista de pasos y el plan se mantienen fuera de este documento hasta que se
apruebe; ver la conversación de cierre. Al ejecutarla, actualizar la sección 2
(inventario) para reflejar lo que quede.
