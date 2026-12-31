#!/usr/bin/env bash
# 前后端一起启动：scripts/start.sh [all|api|web]
exec bash "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/devctl.sh" start "$@"
