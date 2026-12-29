#!/usr/bin/env bash
# Downloads the command line tools for Kubernetes into .tools/ and checks each file against the checksum written here.
#   ./scripts/tools.sh                   all
#   ./scripts/tools.sh helm kubeconform  only these
# Then: export PATH="$PWD/.tools:$PATH"  (in GitHub Actions this happens by itself). Linux, amd64.
set -euo pipefail
cd "$(dirname "$0")/.." && mkdir -p .tools && cd .tools
gh=https://github.com

get() { # url sha256
  curl -fsSL --retry 3 -o download "$1"
  echo "$2  download" | sha256sum -c --quiet
}

for tool in "${@:-helm}" $([ $# -gt 0 ] || echo kubeconform kubectl k3d kind); do
  case $tool in
    helm)
      get https://get.helm.sh/helm-v4.3.3-linux-amd64.tar.gz 6cdf79e68da335e67f615c89c9ff090ff4733dbfef5ee8fd5f93ffbdd7460656
      tar xzf download --strip-components 1 linux-amd64/helm ;;
    kubeconform)
      get $gh/yannh/kubeconform/releases/download/v0.8.0/kubeconform-linux-amd64.tar.gz 9bc2bffbf71f261128533edaf912153948b7ff238f9a531ae6d34466ec287883
      tar xzf download kubeconform ;;
    kubectl)
      get https://dl.k8s.io/release/v1.38.0/bin/linux/amd64/kubectl 1926169e7cc6b4db41157ea544fb523ef2bf610602d2685839e5628fea9c6cdd
      mv download kubectl ;;
    k3d)
      get $gh/k3d-io/k3d/releases/download/v5.9.0/k3d-linux-amd64 06d8f25bc3a971c4eb29e0ff08429b180402db0f4dec838c9eac427e296800a0
      mv download k3d ;;
    kind)
      get $gh/kubernetes-sigs/kind/releases/download/v0.33.0/kind-linux-amd64 aee6151561422756b764a4ae28e7f44cda5af5a9eead3cc9985112b1de8d8e0d
      mv download kind ;;
    *) echo "unknown tool: $tool" >&2; exit 2 ;;
  esac
  chmod +x "$tool" && echo "$tool ok"
done
rm -f download
if [ -n "${GITHUB_PATH:-}" ]; then pwd >> "$GITHUB_PATH"; fi
