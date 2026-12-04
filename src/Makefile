# Built by `sam build` (template.yaml: BuildMethod: makefile). SAM copies src/ to a scratch
# folder, runs `make build-<LogicalId>`, and zips whatever lands in $(ARTIFACTS_DIR).
# Each function gets only the code and libraries it imports: least privilege, for code.

# Linux arm64 wheels for Python 3.12, whatever machine builds it (same reason as the agent zip).
INSTALL = uv pip install --quiet --target "$(ARTIFACTS_DIR)" \
	--python-platform aarch64-manylinux2014 --python-version 3.12 --only-binary :all:
CLEAN = find "$(ARTIFACTS_DIR)" -name __pycache__ -prune -exec rm -rf {} +

# get_order needs only boto3, which the Lambda runtime already has.
build-GetOrderFunction:
	cp -r common tools "$(ARTIFACTS_DIR)/"
	$(CLEAN)

# The interceptor verifies JWTs: PyJWT + cryptography, pinned from uv.lock.
build-IdentityInterceptorFunction:
	cp -r common interceptors "$(ARTIFACTS_DIR)/"
	$(INSTALL) -r interceptors/requirements.txt
	$(CLEAN)
