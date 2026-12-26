#!/usr/bin/env bash
set -euo pipefail
export KUBECONFIG=/etc/kubernetes/admin.conf
uid=$(kubectl get namespace kube-system -o jsonpath='{.metadata.uid}')
hash=$(openssl x509 -in /etc/kubernetes/pki/ca.crt -pubkey -noout | openssl pkey -pubin -outform DER | openssl dgst -sha256 | awk '{print $NF}')
printf '{"uid":"%s","discovery_ca_hash":"sha256:%s"}\n' "$uid" "$hash"
kubectl version -o json
printf '\n'
kubectl get nodes -o json
