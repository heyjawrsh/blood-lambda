# The Lambda base image with Python added, so a Python stand-in can run under
# the emulator that ships in that same base image. Only `run.sh --prove` uses it.
FROM public.ecr.aws/lambda/provided:al2023
RUN dnf install -y python3 && dnf clean all
