#!/usr/bin/env bash
# Rebuild the adapter image and force App Service to actually pull it.
# App Service does NOT re-pull a mutable tag (adapter:poc) on restart, so we pin
# the webapp to the freshly-built image BY DIGEST, which forces a clean pull.
set -uo pipefail
cd /c/Sudipta/AgentAssist
export PYTHONIOENCODING=utf-8 PYTHONUTF8=1
AZ="azure-cli-2.87.0-x64/python.exe -m azure.cli"
RG=rg-audiohook-poc
APP=audiohook-poc-adapter-13b663
ACR=audiohookpoc017935

echo "[1/5] build $(date +%T)"
$AZ acr build --registry $ACR --image adapter:poc . --no-logs >/dev/null 2>&1 &
BPID=$!
# wait for a NEW succeeded run
PREV=$($AZ acr task list-runs --registry $ACR --top 1 --query "[0].runId" -o tsv 2>/dev/null)
for i in $(seq 1 40); do
  sleep 10
  read rid st < <($AZ acr task list-runs --registry $ACR --top 1 --query "[0].[runId,status]" -o tsv 2>/dev/null)
  if [ "$rid" != "$PREV" ]; then
    [ "$st" = "Succeeded" ] && { echo "[2/5] built $rid"; break; }
    [ "$st" = "Failed" ] && { echo "BUILD FAILED $rid"; exit 1; }
  fi
done
wait $BPID 2>/dev/null

echo "[3/5] pin digest"
DIGEST=$($AZ acr repository show -n $ACR --image adapter:poc --query "digest" -o tsv)
ACRPW=$($AZ acr credential show -n $ACR --query "passwords[0].value" -o tsv)
ACRUSER=$($AZ acr credential show -n $ACR --query "username" -o tsv)
$AZ webapp config container set -g $RG -n $APP \
  --container-image-name "$ACR.azurecr.io/adapter@${DIGEST}" \
  --container-registry-url "https://$ACR.azurecr.io" \
  --container-registry-user "$ACRUSER" --container-registry-password "$ACRPW" -o none

echo "[4/5] restart"
$AZ webapp restart -g $RG -n $APP

echo "[5/5] wait for new image"
for i in $(seq 1 14); do
  sleep 15
  h=$(curl -s -m 15 https://$APP.azurewebsites.net/health)
  echo "  try $i: $h"
  echo "$h" | grep -q '"ok"' && { sleep 5; break; }
done
echo "digest=$DIGEST"
echo "DONE $(date +%T)"
