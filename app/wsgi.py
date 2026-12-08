import logging
import os

from .api import create_app

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
app = create_app()

if __name__ == "__main__":     # local dev: python -m app.wsgi  (production uses gunicorn)
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")), threaded=True)
