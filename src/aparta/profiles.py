"""Profile model and persistence (~/.config/aparta/profiles.toml)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .config import (
    azure_config_dir,
    azure_extension_dir,
    bridge_enabled,
    config_dir,
    global_adc_path,
    gcloud_config_dir,
    gh_config_dir,
    load_table,
    save_table,
)
from .fsutil import SafeWriter


def profiles_path() -> Path:
    return config_dir() / "profiles.toml"


MANAGED_ENV_KEYS = (
    "GH_CONFIG_DIR",
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GH_ENTERPRISE_TOKEN",
    "GITHUB_ENTERPRISE_TOKEN",
    "GH_HOST",
    "GLAB_CONFIG_DIR",
    "GLAB_TOKEN",
    "GITLAB_TOKEN",
    "BITBUCKET_TOKEN",
    "CLOUDSDK_CONFIG",
    "CLOUDSDK_ACTIVE_CONFIG_NAME",
    "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE",
    "CLOUDSDK_AUTH_ACCESS_TOKEN",
    "CLOUDSDK_AUTH_IMPERSONATE_SERVICE_ACCOUNT",
    "CLOUDSDK_CORE_ACCOUNT",
    "CLOUDSDK_CORE_PROJECT",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "GCE_METADATA_HOST",
    "GCE_METADATA_IP",
    "GCE_METADATA_ROOT",
    "GOOGLE_CLOUD_PROJECT",
    "GCLOUD_PROJECT",
    "CLOUDSDK_CORE_DISABLE_FILE_LOGGING",
    "AWS_PROFILE",
    "AWS_DEFAULT_PROFILE",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "AWS_SECURITY_TOKEN",
    "AWS_SHARED_CREDENTIALS_FILE",
    "AWS_CONFIG_FILE",
    "AWS_WEB_IDENTITY_TOKEN_FILE",
    "AWS_ROLE_ARN",
    "AZURE_CONFIG_DIR",
    "AZURE_EXTENSION_DIR",
    "AZURE_DEVOPS_EXT_PAT",
    "GIT_CONFIG_GLOBAL",
    "GIT_CONFIG_COUNT",
    "GIT_CONFIG_KEY_0",
    "GIT_CONFIG_VALUE_0",
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_SSH_COMMAND",
    "GIT_AUTHOR_NAME",
    "GIT_AUTHOR_EMAIL",
    "GIT_COMMITTER_NAME",
    "GIT_COMMITTER_EMAIL",
)

GITCONFIG_PROVIDERS = frozenset({"git", "ssh", "azure-devops"})

MANAGED_ENV_PREFIXES = ("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")


def is_managed_env_key(key: str) -> bool:
    return key in MANAGED_ENV_KEYS or key.startswith(MANAGED_ENV_PREFIXES)


def clean_environment(base: Mapping[str, str], overlay: Mapping[str, str]) -> dict[str, str]:
    """Replace every aparta-owned selector instead of layering across clients."""
    clean = {key: value for key, value in base.items() if not is_managed_env_key(key)}
    clean.update(overlay)
    return clean


@dataclass
class Profile:
    name: str
    root: str
    git_email: str
    git_name: str = ""
    ssh_key: str = ""
    ssh_alias: str = ""
    git_host: str = "github.com"
    gh_user: str = ""
    gcloud_account: str = ""
    gcloud_project: str = ""
    gcloud_isolated: bool = False
    gcloud_bridge: bool = True
    gcloud_bridge_port: int = 0
    gcloud_web_reauth: bool = False
    aws_profile: str = ""
    azure_account: str = ""
    azure_tenant: str = ""
    azdo_org: str = ""
    azdo_project: str = ""
    azdo_pat: bool = False
    agents: list[str] = field(default_factory=lambda: ["claude-code"])
    applied_with: str = ""
    adopted_repos: list[str] = field(default_factory=list)

    @property
    def root_path(self) -> Path:
        return Path(self.root).expanduser()

    @property
    def wants_bridge(self) -> bool:
        """Isolated gcloud with the token bridge on: the bridge serves tokens for this profile."""
        return bool(self.gcloud_isolated and self.gcloud_account and self.gcloud_bridge and bridge_enabled())

    @property
    def bridge_active(self) -> bool:
        """SDKs take tokens from the bridge; a global ADC file would shadow it for Go and Node, so it must be gone."""
        return self.wants_bridge and not global_adc_path().exists()

    @property
    def bridge_port(self) -> int:
        if self.gcloud_bridge_port:
            return self.gcloud_bridge_port
        import hashlib

        return 41000 + int(hashlib.sha256(self.name.encode()).hexdigest(), 16) % 8000

    @property
    def bridge_address(self) -> str:
        return f"127.0.0.1:{self.bridge_port}"

    @property
    def adc_path(self) -> Path:
        return self.gcloud_config_dir / "application_default_credentials.json"

    def gcloud_env(self) -> dict[str, str]:
        """The gcloud and Google library selectors among this profile's variables."""
        return {k: v for k, v in self.env().items() if k.startswith(("CLOUDSDK_", "GOOGLE_", "GCLOUD_"))}

    def sdk_env(self) -> dict[str, str]:
        """How Google libraries find this profile's credential: the bridge, or the isolated ADC file."""
        if self.bridge_active:
            return {"GCE_METADATA_HOST": self.bridge_address, "GCE_METADATA_IP": self.bridge_address}
        return {"GOOGLE_APPLICATION_CREDENTIALS": str(self.adc_path)}

    @property
    def gh_config_dir(self) -> Path:
        return gh_config_dir(self.name)

    @property
    def gcloud_config_dir(self) -> Path:
        return gcloud_config_dir(self.name)

    @property
    def azure_config_dir(self) -> Path:
        return azure_config_dir(self.name)

    def provider_env(self) -> dict[str, dict[str, str]]:
        """The variables each configured provider stands for; a provider absent here is not configured."""
        providers: dict[str, dict[str, str]] = {"git": {}}
        if self.ssh_key or self.ssh_alias:
            providers["ssh"] = {"GIT_SSH_COMMAND": f"ssh -i {self.ssh_key} -o IdentitiesOnly=yes"} if self.ssh_key else {}
        if self.gh_user:
            providers["github"] = {"GH_CONFIG_DIR": str(self.gh_config_dir)}
        if self.gcloud_account or self.gcloud_project:
            gcloud = {"CLOUDSDK_ACTIVE_CONFIG_NAME": self.name}
            if self.gcloud_account:
                gcloud["CLOUDSDK_CORE_ACCOUNT"] = self.gcloud_account
            if self.gcloud_project:
                gcloud["CLOUDSDK_CORE_PROJECT"] = self.gcloud_project
                gcloud["GOOGLE_CLOUD_PROJECT"] = self.gcloud_project
                gcloud["GCLOUD_PROJECT"] = self.gcloud_project
            if self.gcloud_isolated:
                gcloud["CLOUDSDK_CONFIG"] = str(self.gcloud_config_dir)
                gcloud["CLOUDSDK_CORE_DISABLE_FILE_LOGGING"] = "1"
                gcloud.update(self.sdk_env())
                providers["adc"] = gcloud
            providers["gcloud"] = gcloud
        if self.aws_profile:
            providers["aws"] = {"AWS_PROFILE": self.aws_profile}
        if self.azure_account or self.azdo_org:
            providers["azure"] = {
                "AZURE_CONFIG_DIR": str(self.azure_config_dir),
                "AZURE_EXTENSION_DIR": str(azure_extension_dir()),
            }
        if self.azdo_org and self.azdo_pat:
            providers["azure-devops"] = {}
        return providers

    @property
    def providers(self) -> list[str]:
        """Every provider this profile can isolate, in a stable order."""
        return list(self.provider_env())

    def env(self) -> dict[str, str]:
        """Environment variables this profile injects into agents."""
        env: dict[str, str] = {}
        for variables in self.provider_env().values():
            env.update(variables)
        env.pop("GIT_SSH_COMMAND", None)
        return env


def load_profiles(path: Path | None = None) -> dict[str, Profile]:
    path = path or profiles_path()
    result: dict[str, Profile] = {}
    for name, raw in load_table(path, "profiles").items():
        fields = {k: v for k, v in raw.items() if k in Profile.__dataclass_fields__ and k != "name"}
        result[name] = Profile(name=name, **fields)
    return result


def save_profiles(
    profiles: dict[str, Profile],
    writer: SafeWriter,
    path: Path | None = None,
) -> None:
    rows = {
        name: {k: v for k, v in asdict(p).items() if k != "name" and v != ""}
        for name, p in profiles.items()
    }
    save_table(path or profiles_path(), "profiles", rows, writer)
