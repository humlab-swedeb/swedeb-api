# Builds the standalone image. The build logic is in build-image; run `./build-image --help`.
#
# Settings come from ../configuration/secrets/.env or, when that is missing, .env in this
# folder (copy .env.example); the build stops when neither exists. Override any of them on
# the command line, for example:
#   make image BACKEND_TAG=v0.7.0 FRONTEND_TAG=v0.11.0
#   make image OPTS=--no-cache
# The image is also tagged latest only when BACKEND_TAG is main or a semantic version.

# Passes settings given on the make command line to build-image. Unset ones come from .env or
# the script's defaults.
export BACKEND_TAG FRONTEND_TAG BACKEND_REPO FRONTEND_REPO IMAGE_NAME IMAGE_TAG DOCKERFILE OPTS

.PHONY: image
image:
	@./build-image

.PHONY: info
info:
	@./build-image --info
