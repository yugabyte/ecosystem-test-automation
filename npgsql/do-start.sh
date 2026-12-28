#!/bin/bash
set -e

# run-app.sh installs the .NET SDK the checkout's global.json asks for
# (utils/dotnet_setup.sh).
printf "Executing run-app.sh ...\n"
./run-app.sh
