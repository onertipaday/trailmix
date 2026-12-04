# trailmix for Linux. The venv sees the distribution's PyGObject
# (python3-gobject, libayatana-appindicator-gtk3) through --system-site-packages,
# so it must be built on the system Python those packages belong to.
SYSTEM_PYTHON ?= /usr/bin/python3
VENV          := .venv
BIN_DIR       ?= $(HOME)/.local/bin
APPS_DIR      ?= $(HOME)/.local/share/applications
AUTOSTART_DIR ?= $(HOME)/.config/autostart
HERE          := $(abspath .)
# e.g. python3.14: a venv only works with the Python minor version it was built on.
PY_NAME       := $(notdir $(realpath $(SYSTEM_PYTHON)))

.PHONY: check-python venv test lint install uninstall autostart doctor run record clean

$(VENV)/pyvenv.cfg:
	uv venv --python $(SYSTEM_PYTHON) --system-site-packages $(VENV)

# After a Fedora upgrade moves the system Python to a new minor version, the
# old venv (and the system PyGObject it borrows) no longer matches: rebuild it.
check-python:
	@if [ -d $(VENV) ] && [ ! -d $(VENV)/lib/$(PY_NAME) ]; then \
		echo "system Python is now $(PY_NAME); rebuilding $(VENV)"; rm -rf $(VENV); fi

venv: check-python $(VENV)/pyvenv.cfg
	uv sync --frozen

test: venv
	uv run --frozen pytest -q

lint: venv
	uv run --frozen ruff check src tests

install: venv
	mkdir -p $(BIN_DIR) $(APPS_DIR)
	ln -sf $(HERE)/$(VENV)/bin/trailmix $(BIN_DIR)/trailmix
	sed 's|@BIN@|$(BIN_DIR)/trailmix|' packaging/trailmix.desktop > $(APPS_DIR)/trailmix.desktop
	@echo "installed: $(BIN_DIR)/trailmix and $(APPS_DIR)/trailmix.desktop"
	@echo "start it from the app grid (trailmix) or run: trailmix"

autostart: install
	mkdir -p $(AUTOSTART_DIR)
	cp $(APPS_DIR)/trailmix.desktop $(AUTOSTART_DIR)/trailmix.desktop

uninstall:
	rm -f $(BIN_DIR)/trailmix $(APPS_DIR)/trailmix.desktop $(AUTOSTART_DIR)/trailmix.desktop

doctor: venv
	uv run --frozen trailmix doctor

run: venv
	uv run --frozen trailmix tray $(if $(OUT),--out $(OUT))

record: venv
	uv run --frozen trailmix record $(if $(OUT),--out $(OUT)) $(if $(STOP_AFTER),--stop-after $(STOP_AFTER))

clean:
	rm -rf $(VENV) .pytest_cache
