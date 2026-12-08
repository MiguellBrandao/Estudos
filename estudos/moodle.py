"""Cliente mínimo para a API REST do Moodle (a mesma que a app oficial usa)."""
import httpx

from . import config


class TokenInvalido(Exception):
    """O token da app expirou ou foi revogado: é preciso fazer login outra vez."""


class MoodleErro(Exception):
    pass


class Moodle:
    def __init__(self, token: str):
        self.token = token
        self.http = httpx.AsyncClient(timeout=httpx.Timeout(60, connect=15),
                                      follow_redirects=True,
                                      headers={"User-Agent": "MoodleMobile estudos-sync"})

    async def close(self):
        await self.http.aclose()

    async def call(self, function: str, **params):
        data = {"wstoken": self.token, "wsfunction": function, "moodlewsrestformat": "json"}
        data.update(_flatten(params))
        r = await self.http.post(f"{config.MOODLE_URL}/webservice/rest/server.php", data=data)
        r.raise_for_status()
        out = r.json()
        if isinstance(out, dict) and out.get("exception"):
            code = out.get("errorcode", "")
            if code in ("invalidtoken", "accessexception") and function == "core_webservice_get_site_info":
                raise TokenInvalido(out.get("message"))
            if code == "invalidtoken":
                raise TokenInvalido(out.get("message"))
            raise MoodleErro(f"{function}: {code} {out.get('message')}")
        return out

    def file_url(self, url: str) -> str:
        if "/pluginfile.php/" in url and "/webservice/pluginfile.php/" not in url:
            url = url.replace("/pluginfile.php/", "/webservice/pluginfile.php/")
        return url + ("&" if "?" in url else "?") + "token=" + self.token

    async def download(self, url: str, max_bytes: int) -> bytes | None:
        async with self.http.stream("GET", self.file_url(url)) as r:
            if r.status_code != 200:
                return None
            if int(r.headers.get("content-length") or 0) > max_bytes:
                return None
            buf = bytearray()
            async for chunk in r.aiter_bytes():
                buf += chunk
                if len(buf) > max_bytes:
                    return None
            # Um token inválido devolve JSON de erro em vez do ficheiro.
            if r.headers.get("content-type", "").startswith("application/json") and b'"invalidtoken"' in buf[:500]:
                raise TokenInvalido("token inválido ao descarregar ficheiro")
            return bytes(buf)


def _flatten(params, prefix=""):
    """Converte dicts/listas no formato key[0][sub]=valor que o Moodle espera."""
    out = {}
    for k, v in params.items():
        name = f"{prefix}[{k}]" if prefix else k
        if isinstance(v, dict):
            out.update(_flatten(v, name))
        elif isinstance(v, (list, tuple)):
            for i, x in enumerate(v):
                if isinstance(x, dict):
                    out.update(_flatten(x, f"{name}[{i}]"))
                else:
                    out[f"{name}[{i}]"] = _scalar(x)
        else:
            out[name] = _scalar(v)
    return out


def _scalar(v):
    if isinstance(v, bool):
        return int(v)
    return v
