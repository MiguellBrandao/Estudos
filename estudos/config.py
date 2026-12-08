import os

MOODLE_URL = os.environ.get("MOODLE_URL", "https://elearning.uab.pt").rstrip("/")
DATABASE_URL = os.environ["DATABASE_URL"]
ACCESS_PASSWORD = os.environ["ACCESS_PASSWORD"]  # palavra-passe da página de login OAuth
ADMIN_SECRET = os.environ["ADMIN_SECRET"]      # para renovar o token por HTTP
PUBLIC_HOST = os.environ.get("PUBLIC_HOST", "estudos.irrivio.com")
TZ = os.environ.get("TZ", "Europe/Lisbon")

# Token inicial da app Moodle; depois de renovado fica guardado na base de dados.
MOODLE_TOKEN = os.environ.get("MOODLE_TOKEN", "")
# Cursos a sincronizar na primeira execução (depois geridos pela ferramenta gerir_cursos).
DEFAULT_COURSES = [int(x) for x in os.environ.get("COURSE_IDS", "").replace(" ", "").split(",") if x]

SYNC_HOUR = int(os.environ.get("SYNC_HOUR", "6"))  # hora local da sincronização diária
MAX_FILE_MB = int(os.environ.get("MAX_FILE_MB", "40"))
