from azure.identity import DefaultAzureCredential
from azure.keyvault.secrets import SecretClient

class KeyVaultClient:
    def __init__(self, vault_url: str) -> None:
        if not vault_url:
            raise ValueError("KEY-VAULT-URL no puede ser vacio")

        try:
            self._client = SecretClient(
                vault_url=vault_url,
                credential=DefaultAzureCredential()
            )
        except Exception as exc:
            raise RuntimeError("Error inicializando cliente de Key Vault") from exc

    def get_secret(self, name: str) -> str:
        try:
            secret = self._client.get_secret(name)
            return secret.value

        except Exception as exc:
            raise RuntimeError("Error inesperado leyendo secret de Key Vault") from exc

    def set_secret(self, name: str, value: str) -> None:
        try:
            self._client.set_secret(name, value)

        except Exception as exc:
            raise RuntimeError("Error inesperado escribiendo secret en Key Vault") from exc
