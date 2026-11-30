from azure.core.exceptions import ClientAuthenticationError, ResourceNotFoundError, ServiceRequestError
from azure.identity import DefaultAzureCredential
from azure.keyvault.secrets import SecretClient


# =========================================================
# Cliente de Key Vault
# =========================================================
class KeyVaultClient:
    def __init__(self, vault_url: str) -> None:
        if not vault_url:
            raise ValueError("KEY_VAULT_URL no puede estar vacio")

        try:
            self._client = SecretClient(
                vault_url=vault_url,
                credential=DefaultAzureCredential()
            )
        except Exception as e:
            raise RuntimeError(f"Error inicializando cliente de Key Vault: {e}") from e

    def get_secret(self, name: str) -> str:
        try:
            secret = self._client.get_secret(name)
            return secret.value
        except ClientAuthenticationError as e:
            raise RuntimeError(
                "No se pudo autenticar contra Azure. "
                "En local ejecuta 'az login' o define credenciales de Service Principal. "
                f"Detalle: {e}"
            ) from e
        except ResourceNotFoundError as e:
            raise RuntimeError(
                f"El secreto '{name}' no existe en Key Vault o no tienes permisos. Detalle: {e}"
            ) from e
        except ServiceRequestError as e:
            raise RuntimeError(
                f"No se pudo conectar al endpoint de Key Vault. Revisa red/firewall. Detalle: {e}"
            ) from e
        except Exception as e:
            raise RuntimeError(f"Error inesperado leyendo secret de Key Vault: {e}") from e
