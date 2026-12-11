"""Depolama ve Bulut Bağlantı Yöneticisi (`modules.storage_manager`).

Yerel ortamda `ayarlar.json` ve `token.json` dosyalarını okur; Streamlit Community Cloud
üzerinde yerel dosyalar bulunmadığında otomatik olarak `st.secrets` içindeki
`GEMINI_API_KEY`, `EVREN_API_KEY` (çoklu anahtar), `DRIVE_FOLDER_ID`, `GOOGLE_TOKEN_JSON` ve `APP_PASSWORD` değerlerini
kullanarak hiçbir kurulum sormadan doğrudan Google Drive'a bağlanır.
"""

from modules.gdrive_manager import (  # noqa: F401
    ARCHIVE_INDEX_FILENAME,
    DEFAULT_CLIENT_SECRET_FILE,
    DEFAULT_LOCAL_ROOT,
    DEFAULT_OAUTH_TOKEN_FILE,
    DEFAULT_SETTINGS_FILE,
    DEFAULT_USAGE_QUOTA_FILE,
    DRIVE_SCOPES,
    DRIVE_SYNC_LEDGER_FILENAME,
    GOOGLE_API_AVAILABLE,
    MANUAL_OAUTH_REDIRECT_URI,
    OAUTHLIB_AVAILABLE,
    QUOTA_COUNTER_FILENAME,
    SYSTEM_FOLDER_NAME,
    StorageManager,
    build_oauth_manual_authorization_url,
    exchange_oauth_code_for_token,
    extract_drive_folder_id,
    format_bytes_human,
    get_background_oauth_listener_state,
    is_running_on_localhost,
    load_persistent_settings,
    load_storage_manager_from_env,
    parse_oauth_token_payload,
    read_streamlit_secret,
    resolve_app_password,
    resolve_cloud_drive_folder_id,
    resolve_cloud_evren_api_keys,
    resolve_cloud_gemini_api_key,
    resolve_cloud_monthly_budget,
    resolve_cloud_oauth_token,
    run_oauth_local_server_flow,
    sanitize_filename,
    save_oauth_token_file,
    save_persistent_settings,
    start_background_oauth_listener,
    validate_oauth_client_config,
)
