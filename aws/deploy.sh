#!/bin/sh
# Creates the probe functions and their triggers in the AWS account the CLI is signed in to.
exec python3 -I "$(dirname "$0")/deployment.py" deploy "$@"
