#!/bin/sh
# Fail closed on upstream changes to the identity checks used by the inject.
set -eu
image=${1:?Pass the Gitea image delivered in this release}
view() {
  docker run --pull=never --rm --network none --user git --entrypoint /usr/local/bin/gitea "$image" embedded view "$1"
}
profile=$(view templates/user/settings/profile.tmpl)
navbar=$(view templates/base/head_navbar.tmpl)
printf '%s\n' "$profile" | grep -F 'id="username" name="name" value="{{.SignedUser.Name}}"' |
  grep -Fq '{{if or (not .SignedUser.IsLocal) ($.UserDisabledFeatures.Contains "change_username") .IsReverseProxy}}disabled{{end}}'
printf '%s\n' "$navbar" | grep -Fq 'data-signed-in-username="{{.SignedUser.Name}}"'
printf '%s\n' "$navbar" | grep -Fq '{{if .IsAdmin}}{{svg "octicon-shield-check" 16 "navbar-admin-badge"}}{{end}}'
