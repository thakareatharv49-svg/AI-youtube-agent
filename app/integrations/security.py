import os
from pathlib import Path
from cryptography.fernet import Fernet
ROOT=Path(__file__).resolve().parents[2]
def _fernet():
    key=os.getenv('TOKEN_ENCRYPTION_KEY','').strip()
    if not key:
        key_file=ROOT/'.token_key'
        if key_file.exists(): key=key_file.read_text().strip()
        else:
            key=Fernet.generate_key().decode(); key_file.write_text(key)
            try: key_file.chmod(0o600)
            except OSError: pass
    return Fernet(key.encode() if isinstance(key,str) else key)
def encrypt_credentials(value): return _fernet().encrypt(value.encode()).decode()
def decrypt_credentials(value): return _fernet().decrypt(value.encode()).decode()
