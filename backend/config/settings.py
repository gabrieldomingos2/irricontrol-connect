# settings.py

import logging
from pathlib import Path
from typing import Optional

from pydantic import Field, HttpUrl, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .models import TemplateSettings
from .templates import TemplateID, default_templates, I18N_KEYWORDS

logger = logging.getLogger("irricontrol")

# .env na raiz do projeto, independente da pasta de onde o uvicorn é iniciado
# (antes o caminho era relativo e, iniciando de outra pasta, o .env era ignorado
# em silêncio — e o servidor subia com as credenciais padrão).
_PROJECT_ROOT = Path(__file__).resolve().parents[2]

# Valores de desenvolvimento que nunca podem valer fora de desenvolvimento.
_DEV_ONLY_PASSWORDS = {"", "123", "your-password-here"}
_DEV_ONLY_JWT_SECRETS = {"", "dev-secret-change-me"}
_MIN_JWT_SECRET_LENGTH = 32
_DEVELOPMENT_ENVIRONMENTS = {"development", "dev", "local"}


class AppSettings(BaseSettings):
    """Configurações principais da aplicação."""

    model_config = SettingsConfigDict(
        env_file=str(_PROJECT_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        # Erro de validação não pode imprimir os valores (senhas, chaves de
        # API) no log do servidor: só o nome do campo e a mensagem.
        hide_input_in_errors=True,
    )

    # --- Configurações Gerais ---
    APP_NAME: str = "Irricontrol Signal Simulator API"
    APP_VERSION: str = "2.2.0"
    API_V1_STR: str = "/api/v1"
    DEFAULT_TEMPLATE_ID: TemplateID = TemplateID.XBEE_PRO_900HP_90DBM
    # Padrão "production" de propósito: se a variável faltar no servidor, vale
    # a configuração segura. Na máquina local, declare ENVIRONMENT=development.
    ENVIRONMENT: str = "production"

    # --- Auth (test environment) ---
    # Fixed admin credentials — override via .env in production.
    # These defaults are only safe in dev/staging: see _validate_production_secrets,
    # which refuses to boot in production if any of them is left unchanged.
    AUTH_ADMIN_USER: str = "admin"
    AUTH_ADMIN_PASSWORD: str = "123"

    # Liberação EXPLÍCITA para usar uma senha fraca do admin (ex.: "123") fora
    # de desenvolvimento. O segredo JWT continua obrigatório e forte: é ele que
    # impede forjar tokens; a senha fraca é uma escolha consciente do dono.
    AUTH_ALLOW_WEAK_ADMIN_PASSWORD: bool = False

    # JWT secret — override in production via .env.
    AUTH_JWT_SECRET: str = "dev-secret-change-me"

    # Token expiry in minutes.
    AUTH_JWT_EXPIRES_MIN: int = 720  # 12h

    # --- CORS ---
    ALLOWED_ORIGINS_CSV: str = Field(
        default=(
            "http://localhost,"
            "http://localhost:8080,"
            "http://127.0.0.1,"
            "http://127.0.0.1:8080,"
            "null,"
            "http://localhost:5173,"
        )
    )
    NETLIFY_APP_URL: Optional[str] = "https://irricontrolconnect.netlify.app"
    BACKEND_PUBLIC_URL: Optional[HttpUrl] = None

    @property
    def IS_DEVELOPMENT(self) -> bool:
        return self.ENVIRONMENT.strip().lower() in _DEVELOPMENT_ENVIRONMENTS

    @property
    def IS_PRODUCTION(self) -> bool:
        return self.ENVIRONMENT.strip().lower() == "production"

    @property
    def ALLOWED_ORIGINS(self) -> list[str]:
        origins = [o.strip() for o in self.ALLOWED_ORIGINS_CSV.split(",") if o.strip()]

        if self.IS_PRODUCTION:
            prod_origins: list[str] = []
            if self.NETLIFY_APP_URL:
                prod_origins.append(self.NETLIFY_APP_URL.strip().rstrip("/"))
            if self.BACKEND_PUBLIC_URL:
                prod_origins.append(str(self.BACKEND_PUBLIC_URL).strip().rstrip("/"))

            # Always allow the known Netlify frontend.
            if "https://irricontrolconnect.netlify.app" not in prod_origins:
                prod_origins.append("https://irricontrolconnect.netlify.app")

            if not prod_origins:
                raise ValueError(
                    "CONFIGURAÇÃO DE SEGURANÇA CRÍTICA AUSENTE: "
                    "Em modo 'production', NETLIFY_APP_URL ou BACKEND_PUBLIC_URL devem ser definidos."
                )
            return sorted(list(set(prod_origins)))

        # development / staging
        dev_origins = list(origins)
        if self.NETLIFY_APP_URL:
            dev_origins.append(self.NETLIFY_APP_URL.strip().rstrip("/"))

        # Ensure the Netlify URL is also included in dev.
        if "https://irricontrolconnect.netlify.app" not in dev_origins:
            dev_origins.append("https://irricontrolconnect.netlify.app")

        if self.BACKEND_PUBLIC_URL:
            dev_origins.append(str(self.BACKEND_PUBLIC_URL).strip().rstrip("/"))

        normalized_dev_origins = {o.lower().rstrip("/") for o in dev_origins if o}
        return sorted(list(normalized_dev_origins))

    # --- Diretórios ---
    BACKEND_DIR: Path = Path(__file__).resolve().parent.parent
    PROJECT_ROOT_DIR: Path = BACKEND_DIR.parent
    STATIC_DIR_NAME: str = "static"
    IMAGENS_DIR_NAME: str = "imagens"
    ARQUIVOS_DIR_NAME: str = "arquivos"
    CACHE_DIR_NAME: str = "cache"
    SIMULATIONS_CACHE_DIR_NAME: str = "simulations"
    ELEVATION_CACHE_DIR_NAME: str = "elevation"

    # --- Limpeza automática de jobs antigos ---
    # Pastas de job (arquivos/<job_id> e static/imagens/<job_id>) mais
    # antigas que isso são removidas periodicamente para não encher o disco.
    JOB_RETENTION_DAYS: int = 30
    JOB_CLEANUP_INTERVAL_HOURS: int = 24

    # Cache em disco do proxy de tiles de satélite (ver services/tile_cache.py).
    TILE_CACHE_MAX_MB: int = 512
    TILE_CACHE_MAX_AGE_DAYS: int = 30

    # Caches de simulação (CloudRF, pago) e de elevação: entradas sem uso há
    # mais que isso são apagadas. Cada acerto de cache renova a data.
    SIM_CACHE_MAX_AGE_DAYS: int = 180
    # Sobras de relatórios (PDF/imagens temporárias de execuções que falharam).
    REPORTS_MAX_AGE_HOURS: int = 24

    @property
    def STATIC_DIR_PATH(self) -> Path:
        return self.BACKEND_DIR / self.STATIC_DIR_NAME

    @property
    def IMAGENS_DIR_PATH(self) -> Path:
        return self.STATIC_DIR_PATH / self.IMAGENS_DIR_NAME

    @property
    def ARQUIVOS_DIR_PATH(self) -> Path:
        return self.BACKEND_DIR / self.ARQUIVOS_DIR_NAME

    @property
    def SIMULATIONS_CACHE_PATH(self) -> Path:
        return (
            self.ARQUIVOS_DIR_PATH
            / self.CACHE_DIR_NAME
            / self.SIMULATIONS_CACHE_DIR_NAME
        )

    @property
    def ELEVATION_CACHE_PATH(self) -> Path:
        return (
            self.ARQUIVOS_DIR_PATH
            / self.CACHE_DIR_NAME
            / self.ELEVATION_CACHE_DIR_NAME
        )

    @property
    def ENTITY_KEYWORDS(self) -> dict[str, list[str]]:
        consolidated: dict[str, list[str]] = {}
        for entity, lang_map in I18N_KEYWORDS.items():
            all_keywords = [
                w.strip()
                for words in lang_map.values()
                for w in words
                if w.strip()
            ]
            consolidated[entity] = sorted(set(all_keywords))
        return consolidated

    # --- CloudRF ---
    CLOUDRF_API_KEY: Optional[str] = None
    CLOUDRF_API_URL: HttpUrl = Field(default="https://api.cloudrf.com/area")
    HTTP_TIMEOUT: float = 60.0
    # Teto da simulação CloudRF somando as tentativas (s).
    CLOUDRF_TOTAL_TIMEOUT: float = 150.0
    LOG_LEVEL: str = "INFO"
    HTTP_MAX_CONNECTIONS: int = 100
    HTTP_MAX_KEEPALIVE: int = 20
    HTTP_HTTP2: bool = True

    # --- Campos que antes eram lidos com getattr(settings, ..., padrão) sem
    # estar declarados: o .env/Render os ignorava em silêncio (extra="ignore").
    # Mesmos padrões de antes.
    DEBUG: bool = False  # detalhes do erro nas respostas 500 — nunca em produção
    DEFAULT_LANG: str = "pt-br"
    LOCALES_DIR: Optional[str] = None
    FONTS_DIR: Optional[str] = None
    LOG_TO_FILE: bool = True
    LOG_FILE: str = "logs/irricontrol_app.log"
    LOG_DIR: str = ""
    LOG_MAX_BYTES: int = 10 * 1024 * 1024
    LOG_BACKUP_COUNT: int = 5
    LOG_CAPTURE_THIRD_PARTY: bool = True

    # --- Mapbox (3D line-of-sight view) ---
    # Served to the frontend only after login via GET /simulation/mapbox_token
    # instead of being hardcoded in the JS bundle. See .env.example.
    MAPBOX_ACCESS_TOKEN: Optional[str] = None

    @property
    def LOG_LEVEL_INT(self) -> int:
        return getattr(logging, str(self.LOG_LEVEL).upper(), logging.INFO)

    # --- Parâmetros de Simulação ---
    SIM_ALPHA_THRESHOLD: int = Field(
        default=50,
        description="Opacidade mínima do pixel para considerar área coberta (0-255)",
    )
    SIM_ELEVATION_STEPS: int = Field(
        default=50,
        description="Número de segmentos no cálculo do perfil de elevação",
    )
    SIM_MAX_LOS_TASKS: int = Field(
        default=64,
        description="Limite de análises de visada (LOS) simultâneas para proteger APIs externas",
    )

    # --- Templates ---
    TEMPLATES_DISPONIVEIS: list[TemplateSettings] = Field(default_factory=default_templates)
    TEMPLATES_DESABILITADOS: list[str] = Field(
        default_factory=lambda: [TemplateID.BRAZIL_V6_100DBM.value],
        description="Templates listados mas temporariamente bloqueados",
    )

    # --- Métodos ---
    def obter_template(self, template_id: str | TemplateID) -> TemplateSettings:
        """Busca um template por ID, retornando o default se não encontrado."""
        id_value = template_id.value if isinstance(template_id, TemplateID) else str(template_id)
        template_obj = next((t for t in self.TEMPLATES_DISPONIVEIS if t.id == id_value), None)

        if not template_obj:
            logger.warning(
                "Template '%s' não encontrado. Usando padrão '%s'.",
                id_value,
                self.DEFAULT_TEMPLATE_ID.value,
            )
            default_t = next(
                (t for t in self.TEMPLATES_DISPONIVEIS if t.id == self.DEFAULT_TEMPLATE_ID.value),
                None,
            )
            if default_t:
                return default_t
            raise KeyError(
                f"Template '{id_value}' não encontrado e default '{self.DEFAULT_TEMPLATE_ID.value}' ausente."
            )

        return template_obj

    def listar_templates_ids(self) -> list[str]:
        """Retorna uma lista com os IDs (strings) de todos os templates disponíveis."""
        return [t.id for t in self.TEMPLATES_DISPONIVEIS]

    def listar_templates_permitidos(self) -> list[str]:
        """Lista de templates habilitados para uso (exclui os bloqueados)."""
        bloqueados = set(self.TEMPLATES_DESABILITADOS)
        return [t.id for t in self.TEMPLATES_DISPONIVEIS if t.id not in bloqueados]

    def listar_templates_com_status(self) -> list[dict[str, str | bool]]:
        """Lista templates indicando se estão desativados."""
        bloqueados = set(self.TEMPLATES_DESABILITADOS)
        return [{"id": t.id, "disabled": t.id in bloqueados} for t in self.TEMPLATES_DISPONIVEIS]

    def template_desabilitado(self, template_id: str | TemplateID) -> bool:
        tid = template_id.value if isinstance(template_id, TemplateID) else str(template_id)
        return tid in set(self.TEMPLATES_DESABILITADOS)

    @model_validator(mode="after")
    def _validate_production_secrets(self):
        """
        Recusa subir com as credenciais de desenvolvimento fora de
        desenvolvimento. Falha FECHADA: só os ambientes declarados
        explicitamente como desenvolvimento ("development", "dev", "local")
        aceitam os padrões. Antes bastava ENVIRONMENT faltar ou vir escrito
        diferente de "production" para o servidor aceitar admin/123 e um
        segredo JWT público (com ele qualquer um forja um token válido).
        """
        if self.IS_DEVELOPMENT:
            return self

        weak: list[str] = []
        if self.AUTH_ADMIN_PASSWORD.strip() == "":
            weak.append("AUTH_ADMIN_PASSWORD (vazia)")
        elif self.AUTH_ADMIN_PASSWORD.strip() in _DEV_ONLY_PASSWORDS and not self.AUTH_ALLOW_WEAK_ADMIN_PASSWORD:
            # Senha simples do admin é escolha do dono: só avisa no log, não trava.
            logger.warning("AUTH_ADMIN_PASSWORD está com um valor de desenvolvimento.")
        secret = self.AUTH_JWT_SECRET.strip()
        if secret in _DEV_ONLY_JWT_SECRETS:
            weak.append("AUTH_JWT_SECRET (valor padrão de desenvolvimento)")
        elif len(secret) < _MIN_JWT_SECRET_LENGTH:
            weak.append(f"AUTH_JWT_SECRET (menos de {_MIN_JWT_SECRET_LENGTH} caracteres)")

        if weak:
            raise ValueError(
                "CONFIGURAÇÃO DE SEGURANÇA CRÍTICA AUSENTE: "
                f"com ENVIRONMENT={self.ENVIRONMENT!r}, {'; '.join(weak)}. "
                "Defina valores fortes nas variáveis de ambiente antes de subir "
                "(ou use ENVIRONMENT=development só na máquina local). Para manter "
                "de propósito uma senha simples do admin, defina "
                "AUTH_ALLOW_WEAK_ADMIN_PASSWORD=true."
            )
        return self

    @model_validator(mode="after")
    def _validate_templates(self):
        ids = [t.id for t in self.TEMPLATES_DISPONIVEIS]
        if len(ids) != len(set(ids)):
            dupes = sorted({i for i in ids if ids.count(i) > 1})
            raise ValueError(f"IDs de template duplicados: {dupes}")

        if self.DEFAULT_TEMPLATE_ID.value not in ids:
            raise ValueError(
                f"DEFAULT_TEMPLATE_ID '{self.DEFAULT_TEMPLATE_ID.value}' não está em TEMPLATES_DISPONIVEIS"
            )

        invalid_disabled = sorted({i for i in self.TEMPLATES_DESABILITADOS if i not in ids})
        if invalid_disabled:
            raise ValueError(f"TEMPLATES_DESABILITADOS com IDs desconhecidos: {invalid_disabled}")

        return self


# Instância global
settings = AppSettings()
