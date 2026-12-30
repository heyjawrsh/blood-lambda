#!/bin/sh
# Deletes what aws/deploy.sh created, using the manifest it wrote.
exec python3 -I "$(dirname "$0")/deployment.py" teardown "$@"
