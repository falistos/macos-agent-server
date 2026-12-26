#!/bin/sh
# Re-applies macOS headless server launchctl disables at every login (recent macOS releases
# reset SIP-protected user agent disable overrides across reboots) and stops consumer analysis
# daemons that fired during login.
set -u
uid=$(id -u)

for agent in \
  com.apple.photoanalysisd \
  com.apple.mediaanalysisd \
  com.apple.cloudphotod \
  com.apple.photolibraryd \
  com.apple.parsecd \
  com.apple.parsec-fbf \
  com.apple.suggestd \
  com.apple.intelligenceplatformd \
  com.apple.intelligencetasksd \
  com.apple.intelligenceflowd \
  com.apple.intelligencecontextd \
  com.apple.knowledgeconstructiond \
  com.apple.spotlightknowledged \
  com.apple.hybridsearchd \
  com.apple.peopled \
  com.apple.ap.promotedcontentd \
  com.apple.tipsd \
  com.apple.triald \
  com.apple.duetexpertd \
  com.apple.gamed \
  com.apple.ScreenTimeAgent \
  com.apple.Siri.agent \
  com.apple.assistantd \
  com.apple.siriknowledged
do
  launchctl disable "gui/$uid/$agent" >/dev/null 2>&1 || true
done

for proc in photoanalysisd mediaanalysisd cloudphotod "Siri AI" TGOnDeviceInferenceProviderService; do
  killall "$proc" >/dev/null 2>&1 || true
done
