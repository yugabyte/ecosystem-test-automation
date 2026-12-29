# Sourced by the C# stages: puts on PATH the .NET SDK that the checkout's
# global.json asks for, plus the runtimes the tests target, installing them
# with Microsoft's dotnet-install.sh when missing (the build agents have no
# .NET of their own).
#
#   source "$WORKSPACE/integrations/utils/dotnet_setup.sh" <checkout dir> [runtime channel ...]
#
# DOTNET_INSTALL_DIR (default $HOME/.dotnet) is where they go; dotnet-install.sh
# skips what is already there, so agents reuse it across builds.

dotnet_setup() {
    local repo=$1
    shift
    # .NET needs libicu for culture data. Its globalization-invariant mode runs
    # without, but then culture-dependent tests fail as if the driver broke them.
    # Not `ldconfig -p | grep -q`: under pipefail that fails when grep finds the
    # library and exits before ldconfig is done writing (build 8403).
    local libs
    libs=$(ldconfig -p 2> /dev/null) || true
    if [[ "$libs" != *libicuuc* ]]; then
        echo "ERROR: no libicu on this agent ($(hostname)); the .NET tests need it. Install the libicu package on the agent's image, or rerun on another agent."
        return 1
    fi
    local dir="${DOTNET_INSTALL_DIR:-$HOME/.dotnet}"
    mkdir -p "$dir" || return 1
    local installer="$dir/dotnet-install.sh"
    if [ ! -x "$installer" ]; then
        curl -sSfL https://dot.net/v1/dotnet-install.sh -o "$installer" || return 1
        chmod +x "$installer"
    fi
    local sdk=""
    if [ -f "$repo/global.json" ]; then
        sdk=$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["sdk"]["version"])' "$repo/global.json")
    fi
    if [[ "$sdk" =~ ^[0-9]+\.[0-9]+\.[1-9][0-9]{2}$ ]]; then
        "$installer" --jsonfile "$repo/global.json" --install-dir "$dir" --no-path || return 1
    elif [ -n "$sdk" ]; then
        # Not an SDK release (e.g. "8.0.0" with rollForward): the latest SDK of that channel.
        "$installer" --channel "$(echo "$sdk" | cut -d. -f1-2)" --install-dir "$dir" --no-path || return 1
    else
        "$installer" --channel LTS --install-dir "$dir" --no-path || return 1
    fi
    local channel
    for channel in "$@"; do
        "$installer" --channel "$channel" --runtime dotnet --install-dir "$dir" --no-path || return 1
    done
    export DOTNET_ROOT="$dir"
    export PATH="$dir:$PATH"
    export DOTNET_CLI_TELEMETRY_OPTOUT=1
    export DOTNET_NOLOGO=1
    export DOTNET_SKIP_FIRST_TIME_EXPERIENCE=1
    # Npgsql strong-name signs its assemblies with SHA-1. The EL9 agents'
    # system crypto policy refuses SHA-1 signatures, so csc fails with
    # "error:03000098:digital envelope routines::invalid digest". This EL9
    # OpenSSL switch re-allows them for this build only.
    export OPENSSL_ENABLE_SHA1_SIGNATURES=1
    dotnet --info | head -n 12
}

dotnet_setup "$@"
