#!/usr/bin/env bash
# 前后端一起停止：scripts/stop.sh [all|api|web]
exec bash "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/devctl.sh" stop "$@"
