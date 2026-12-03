import gi

gi.require_version('Secret', '1')
import logging

from gi.repository import GLib, Secret

logger = logging.getLogger(__name__)

# Define the schema for our API key
# The org.freedesktop.Secret.Generic schema is standard for simple passwords/keys
SECRET_SCHEMA = Secret.Schema.new("org.freedesktop.Secret.Generic",
    Secret.SchemaFlags.NONE,
    {
        "application": Secret.SchemaAttributeType.STRING,
    }
)

SECRET_ATTRIBUTES = {
    "application": "com.nedrichards.octopusagile"
}


def store_api_key(api_key: str) -> bool:
    """
    Securely stores the API key in the system keyring.
    """
    try:
        Secret.password_store_sync(
            SECRET_SCHEMA,
            SECRET_ATTRIBUTES,
            Secret.COLLECTION_DEFAULT,
            "Agile Rates API Key",
            api_key,
            None
        )
        logger.info("Successfully stored API key in secret service")
        return True
    except GLib.Error as exc:
        logger.error("Failed to store API key in secret service: %s", type(exc).__name__)
        return False


def get_api_key(*, raise_on_error=False) -> str | None:
    """
    Retrieves the API key from the system keyring.
    Set raise_on_error to distinguish unavailable credentials from a missing key.
    """
    try:
        password = Secret.password_lookup_sync(
            SECRET_SCHEMA,
            SECRET_ATTRIBUTES,
            None
        )
        return password
    except GLib.Error as exc:
        logger.error("Failed to lookup API key from secret service: %s", type(exc).__name__)
        if raise_on_error:
            raise
        return None


def get_api_key_async(on_ready):
    """Load credentials without blocking construction of a GTK dialog."""
    def finished(_source, result, _user_data):
        try:
            password = Secret.password_lookup_finish(result)
        except GLib.Error as exc:
            logger.error("Failed to lookup API key from secret service: %s", type(exc).__name__)
            password = None
        on_ready(password)

    Secret.password_lookup(SECRET_SCHEMA, SECRET_ATTRIBUTES, None, finished, None)


def save_api_key_async(api_key, on_saved):
    """Store or clear a credential without blocking GTK account actions."""
    def finished(_source, result, _user_data):
        try:
            saved = (Secret.password_store_finish(result) if api_key
                     else Secret.password_clear_finish(result))
            # Clearing an already empty store is a successful user operation.
            succeeded = bool(saved) if api_key else True
        except GLib.Error as exc:
            logger.error("Failed to save API key in secret service: %s", type(exc).__name__)
            succeeded = False
        on_saved(succeeded)

    if api_key:
        Secret.password_store(SECRET_SCHEMA, SECRET_ATTRIBUTES, Secret.COLLECTION_DEFAULT,
                              "Octopus Energy API Key", api_key, None, finished, None)
    else:
        Secret.password_clear(SECRET_SCHEMA, SECRET_ATTRIBUTES, None, finished, None)


def clear_api_key() -> bool:
    """
    Removes the API key from the system keyring.
    """
    try:
        Secret.password_clear_sync(
            SECRET_SCHEMA,
            SECRET_ATTRIBUTES,
            None
        )
        logger.info("Successfully cleared API key from secret service")
        return True
    except GLib.Error as exc:
        logger.error("Failed to clear API key from secret service: %s", type(exc).__name__)
        return False
