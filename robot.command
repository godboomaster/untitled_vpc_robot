#!/bin/sh
# Отдельный трей робота; приложение собирается общей панелью Virtual Persona.
set -eu
robot_project_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
robot_desktop_dir="$robot_project_dir/../virtual-persona-core/desktop"
robot_bundle="$robot_desktop_dir/src-tauri/target/release/bundle/macos/Virtual Persona.app"
if [ ! -d "$robot_bundle" ]; then
    printf '%s\n' 'Сначала соберите общую панель в папке:' "$robot_desktop_dir" 'Команда: npm run build:mac' >&2
    exit 1
fi
exec /usr/bin/open -n "$robot_bundle" --args --robot
