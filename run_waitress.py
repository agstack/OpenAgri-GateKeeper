"""Starts GateKeeper under the Waitress server on APP_HOST:APP_PORT (default 0.0.0.0:8001)."""

import logging
import warnings
import os

from waitress import serve
from gatekeeper.wsgi import application
from gatekeeper.server_options import waitress_options

host = os.getenv('APP_HOST', '0.0.0.0')
port = int(os.getenv('APP_PORT', '8001'))

logging.basicConfig(filename='logs/waitress.log', level=logging.INFO)

warnings.filterwarnings("ignore")

options = waitress_options()

# Print the binding information for confirmation
print(
    f"Serving Django application on http://{host}:{port} with {options['threads']} threads, "
    f"{options['channel_timeout']} s idle timeout"
)

serve(application, host=host, port=port, **options)
