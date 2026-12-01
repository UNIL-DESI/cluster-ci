#!/bin/sh
case "$1" in
    *Username*|*username*) printf '%s\n' "x-access-token" ;;
    *) printf '%s\n' "${CLUSTER_CI_GIT_TOKEN:-${GH_TOKEN:-${GITHUB_PAT:-}}}" ;;
esac
