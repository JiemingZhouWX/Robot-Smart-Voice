#!/bin/bash
set -e
export ROS_DOMAIN_ID="${ROS_DOMAIN_ID:-22}"
export ROS_LOCALHOST_ONLY=0
export RMW_IMPLEMENTATION=rmw_cyclonedds_cpp
export CYCLONEDDS_URI='<CycloneDDS><Domain Id="any"><General><Interfaces><NetworkInterface name="lo" multicast="true"/></Interfaces><AllowMulticast>true</AllowMulticast></General></Domain></CycloneDDS>'
source /opt/ros/humble/setup.bash
SERIAL="${FACE_SERIAL:-/dev/ttyHEAD}"
if [ ! -e "$SERIAL" ]; then
  echo "Head-screen serial alias missing: $SERIAL; refusing ambiguous ttyACM fallback" >&2
  exit 1
fi
SCRIPT_DIR="$(cd -- "$(dirname -- "$0")" && pwd)"
exec python3 "$SCRIPT_DIR/face_bridge.py" --ros-args \
  -p serial_port:="$SERIAL" -p map_file:="$SCRIPT_DIR/expression_map.json"
