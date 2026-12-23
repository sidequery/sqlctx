PROJ_DIR := $(dir $(abspath $(lastword $(MAKEFILE_LIST))))
.DEFAULT_GOAL := all

# The rules below build into the current directory. Run them from the build
# folder, through mbx when it manages one, so C++ compiles are cached too.
BUILD_DIR := $(shell SQLCTX_DUCKDB_BUILD_DIR="$(SQLCTX_DUCKDB_BUILD_DIR)" "$(PROJ_DIR)scripts/build_dir.sh")
ifeq ($(BUILD_DIR),)
$(error No folder to build in)
endif
ifneq ($(BUILD_DIR),$(patsubst %/,%,$(realpath $(PROJ_DIR))))
ifneq ($(realpath $(BUILD_DIR)),$(realpath $(CURDIR)))
OUTSIDE := 1
endif
# mbx caches a compile only if it knows the folders it reads and writes.
export SQLCTX_DUCKDB_BUILD_DIR := $(BUILD_DIR)
export MBX_TARGET_DIR := $(BUILD_DIR)
export TMPDIR := $(BUILD_DIR)/tmp
EXT_FLAGS += -DSQLCTX_CARGO_TARGET_DIR="$(BUILD_DIR)/cargo"
endif

ifdef OUTSIDE
GOALS := $(or $(MAKECMDGOALS),all)
.PHONY: $(GOALS) outside
$(GOALS): outside
	@:
outside:
	@mkdir -p "$(TMPDIR)"
	@echo "Building in $(BUILD_DIR)"
	+@$(if $(shell command -v mbx),mbx exec --project-root "$(PROJ_DIR)..") $(MAKE) -C "$(BUILD_DIR)" -f "$(PROJ_DIR)Makefile" $(GOALS)
else

# Configuration of extension
EXT_NAME=sqlctx
EXT_CONFIG=${PROJ_DIR}extension_config.cmake
SUPPORTED_DUCKDB_VERSION := v1.5.6
SUPPORTED_DUCKDB_2 := v2.0.1
SUPPORTED_DUCKDB_NEXT := v2.0-cyanoptera
# Pin the moving development branch to the native PEG API exercised by CI.
DUCKDB_NEXT_COMMIT := 80e17fc252edd6d9e9b090ae00a1100daef4876a
DUCKDB_VERSION ?= $(SUPPORTED_DUCKDB_VERSION)
# DuckDB 2.0 derives a development ABI from the commit count unless the
# release version is supplied. Use the tag on the source being compiled.
OVERRIDE_GIT_DESCRIBE ?= $(filter $(SUPPORTED_DUCKDB_2),$(shell git -C $(DUCKDB_SRCDIR) tag --points-at HEAD 2>/dev/null))
# Exercise coexistence with the parser override preloaded by packaged shells.
DEFAULT_TEST_EXTENSION_DEPS := autocomplete

.PHONY: deps
deps:
	@case "$(DUCKDB_VERSION)" in \
		$(SUPPORTED_DUCKDB_VERSION)|$(SUPPORTED_DUCKDB_2)|$(SUPPORTED_DUCKDB_NEXT)) ;; \
		*) echo "Use DUCKDB_VERSION=$(SUPPORTED_DUCKDB_VERSION), $(SUPPORTED_DUCKDB_2), or $(SUPPORTED_DUCKDB_NEXT)."; exit 1 ;; \
	esac
	@if [ ! -d duckdb/.git ]; then \
		rm -rf duckdb; \
		git clone --depth 1 --branch $(DUCKDB_VERSION) https://github.com/duckdb/duckdb.git duckdb; \
	fi
	@if [ "$(DUCKDB_VERSION)" = "$(SUPPORTED_DUCKDB_NEXT)" ]; then \
		git -C duckdb fetch --depth 1 origin $(DUCKDB_NEXT_COMMIT); \
		git -C duckdb checkout --detach $(DUCKDB_NEXT_COMMIT); \
	else \
		git -C duckdb fetch --depth 1 origin refs/tags/$(DUCKDB_VERSION):refs/tags/$(DUCKDB_VERSION); \
		git -C duckdb checkout $(DUCKDB_VERSION); \
	fi
	@test -f $(PROJ_DIR)extension-ci-tools/makefiles/duckdb_extension.Makefile || \
		(echo "extension-ci-tools is missing from this checkout" && exit 1)

# Include the Makefile from extension-ci-tools
include $(PROJ_DIR)extension-ci-tools/makefiles/duckdb_extension.Makefile
endif
