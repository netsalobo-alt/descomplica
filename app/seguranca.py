import base64
import hashlib
import hmac
import os
import secrets
import time

from cryptography.fernet import Fernet, InvalidToken

SECRET_KEY = os.environ.get("SECRET_KEY", "")


def checar_config():
    if len(SECRET_KEY) < 32:
        raise SystemExit(
            "Defina a variável SECRET_KEY com pelo menos 32 caracteres "
            "(ex.: gere com: openssl rand -hex 32). Ela protege as sessões e os certificados.")


# ---------------------------------------------------------------- senhas
def hash_senha(senha: str) -> str:
    sal = secrets.token_bytes(16)
    h = hashlib.scrypt(senha.encode(), salt=sal, n=2**14, r=8, p=1, dklen=32)
    return "scrypt$" + base64.b64encode(sal).decode() + "$" + base64.b64encode(h).decode()


def conferir_senha(senha: str, guardado: str) -> bool:
    try:
        _, sal_b64, h_b64 = guardado.split("$")
        sal, h = base64.b64decode(sal_b64), base64.b64decode(h_b64)
    except ValueError:
        return False
    novo = hashlib.scrypt(senha.encode(), salt=sal, n=2**14, r=8, p=1, dklen=32)
    return hmac.compare_digest(novo, h)


def senha_fraca(senha: str) -> str | None:
    if len(senha) < 8:
        return "A senha precisa ter pelo menos 8 caracteres."
    return None


# ------------------------------------------------- cifra dos certificados
def _fernet() -> Fernet:
    chave = hashlib.sha256(("descomplica-cert:" + SECRET_KEY).encode()).digest()
    return Fernet(base64.urlsafe_b64encode(chave))


def cifrar(dados: bytes) -> bytes:
    return _fernet().encrypt(dados)


def decifrar(dados: bytes) -> bytes:
    try:
        return _fernet().decrypt(dados)
    except InvalidToken:
        raise ValueError("Não foi possível abrir o certificado guardado. "
                         "A SECRET_KEY mudou? Cadastre o certificado de novo.")


# --------------------------------------------------- limite de tentativas
_falhas: dict[str, list[float]] = {}


def bloqueado(chave: str, limite=5, janela=900) -> bool:
    agora = time.time()
    lst = [t for t in _falhas.get(chave, []) if agora - t < janela]
    _falhas[chave] = lst
    return len(lst) >= limite


def registrar_falha(chave: str):
    _falhas.setdefault(chave, []).append(time.time())


def limpar_falhas(chave: str):
    _falhas.pop(chave, None)
