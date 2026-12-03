.PHONY: build clean

# Python version on the deploy host; compiled wheels must match it, not the local Python
VPS_PYTHON ?= 3.13

# deploy.sh binary_service expects build/imap-tool and build/lib/
build:
	rm -rf build
	mkdir -p build/lib
	uv pip install --target build/lib --python-version $(VPS_PYTHON) --python-platform x86_64-unknown-linux-gnu ".[mcp]"
	rm -f build/lib/.lock
	printf '%s\n' '#!/bin/bash' \
		'set -euo pipefail' \
		'export PYTHONPATH="$$(dirname "$$(readlink -f "$$0")")/../lib/imap-tool$${PYTHONPATH:+:$$PYTHONPATH}"' \
		'exec python3 -m imap_tool "$$@"' > build/imap-tool
	chmod +x build/imap-tool

clean:
	rm -rf build/ *.egg-info
