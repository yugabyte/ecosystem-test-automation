#!/bin/bash
set -e

printf "Installing cargo ...\n"
curl https://sh.rustup.rs -sSf > cargo_install.sh
chmod +x cargo_install.sh
./cargo_install.sh -y
source "$HOME/.cargo/env"
printf "cargo Installed ...\n"

printf "Executing run-app.sh ...\n"
./run-app.sh
