# Sourced by the client checks. Docker Hub rate limits pulls that don't log in, and shared CI runners
# hit that limit (a 429, which docker reports as "incorrect username or password"), so each image is
# pulled from a public mirror first and from Docker Hub only if the mirror can't supply it. The
# mirror can evict an image or hit its own quota.
#
# Usage: image=$(pull_image <mirror ref> <Docker Hub ref>)
# Pin both refs to the same digest, so either pull gives the same image. Prints the ref that was
# pulled. Only the pull falls back; a failure of the container itself isn't retried.
pull_image() {
  local mirror=$1 hub=$2 mirror_err hub_err
  if mirror_err=$(docker pull --quiet "$mirror" 2>&1 >/dev/null); then
    echo "$mirror"
    return
  fi
  echo "Couldn't pull $mirror, so pulling $hub instead: $mirror_err" >&2
  if hub_err=$(docker pull --quiet "$hub" 2>&1 >/dev/null); then
    echo "$hub"
    return
  fi
  echo "Couldn't pull $hub either: $hub_err" >&2
  return 1
}
