#!/usr/bin/env bash
# 前后端一起重启：scripts/restart.sh [all|api|web]
exec bash "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/devctl.sh" restart "$@"
