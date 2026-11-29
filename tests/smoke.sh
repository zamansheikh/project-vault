#!/bin/zsh
# Smoke test: runs src/vault against a throwaway projects folder and checks
# backups, versions, missing sources, restores and an encrypted copy.
# It never touches your real vault, config, background job or login Keychain.
#
#   zsh tests/smoke.sh

emulate -R zsh
export PATH="/usr/bin:/bin:/usr/sbin:/sbin:$PATH"
HERE="${0:A:h}"
V="$HERE/../src/vault"
T=$(mktemp -d "${TMPDIR:-/tmp}/pv-smoke.XXXXXX")
P="$T/projects"
KC="$T/test.keychain-db"
export VAULT_CONFIG="$T/no-config" VAULT_ROOT="$P" VAULT_KEYCHAIN="$KC"
VA="$P/_ProjectVault"
pass=0 failed=0

cleanup() { security delete-keychain "$KC" 2>/dev/null; rm -rf "$T" }
trap cleanup EXIT

check() {   # check "what" command...
  local what=$1; shift
  if "$@" >/dev/null 2>&1; then print -P "  %F{green}ok%f    $what"; (( pass++ ))
  else print -P "  %F{red}FAIL%f  $what"; (( failed++ )); fi
}
vault() { zsh "$V" "$@" }

print "Project Vault smoke test in $T"

# A repo with an ignored .env, a tracked file, a keystore and noise.
mkdir -p "$P/acme/shop-app/android/app" "$P/acme/shop-app/node_modules/x" "$P/notes"
(cd "$P/acme/shop-app" && git init -q && printf '.env\n*.jks\nandroid/key.properties\nnode_modules\n' > .gitignore \
  && echo 'tracked' > README.md && git add -A && git -c user.email=t@t -c user.name=t commit -qm init)
echo 'API_KEY=one' > "$P/acme/shop-app/.env"
echo 'TEMPLATE=1'  > "$P/acme/shop-app/.env.example"
echo 'storePassword=x' > "$P/acme/shop-app/android/key.properties"
head -c 1024 /dev/urandom > "$P/acme/shop-app/android/app/upload.jks"
echo 'NOPE=1' > "$P/acme/shop-app/node_modules/x/.env"
echo 'loose=1' > "$P/notes/credentials.json"

vault sync -q >/dev/null
check "first sync backs up .env"                  test -f "$VA/current/acme/shop-app/.env"
check "first sync backs up the keystore"          test -f "$VA/current/acme/shop-app/android/app/upload.jks"
check "first sync backs up key.properties"        test -f "$VA/current/acme/shop-app/android/key.properties"
check "non-repo credentials.json is backed up"    test -f "$VA/current/notes/credentials.json"
check ".env.example is skipped"                   test ! -e "$VA/current/acme/shop-app/.env.example"
check "tracked files are skipped"                 test ! -e "$VA/current/acme/shop-app/README.md"
check "node_modules is skipped"                   test ! -e "$VA/current/acme/shop-app/node_modules"
check "INDEX.md is written"                       grep -q 'acme/shop-app' "$VA/INDEX.md"

echo 'API_KEY=two' > "$P/acme/shop-app/.env"; vault sync -q >/dev/null
echo 'API_KEY=three' > "$P/acme/shop-app/.env"; vault sync -q >/dev/null
check "two edits make v1 and v2 in history"       zsh -c "ls -A '$VA/history/acme/shop-app/' | grep -c '^\.env\.v[12]_' | grep -qx 2"
check "current copy is the newest content"        grep -qx 'API_KEY=three' "$VA/current/acme/shop-app/.env"
check "vault history lists v3 as current"         zsh -c "zsh '$V' history acme/shop-app/.env | grep -q 'v3.*(current)'"
check "vault diff shows the change"               zsh -c "zsh '$V' diff acme/shop-app/.env | grep -q '^+API_KEY=three'"

rm -rf "$P/acme/shop-app"
check "status reports the missing source"         zsh -c "zsh '$V' status | grep -q 'MISSING.*acme/shop-app/.env'"
vault sync -q >/dev/null
check "the vault keeps files of a lost project"   test -f "$VA/current/acme/shop-app/.env"
check "INDEX.md lists the missing source"         grep -q 'Source missing' "$VA/INDEX.md"

vault restore acme/shop-app </dev/null >/dev/null
check "restore brings the project's files back"   grep -qx 'API_KEY=three' "$P/acme/shop-app/.env"
check "restore brings the keystore back"          cmp -s "$P/acme/shop-app/android/app/upload.jks" "$VA/current/acme/shop-app/android/app/upload.jks"
echo 'LOCAL=edit' > "$P/acme/shop-app/.env"
vault restore acme/shop-app/.env </dev/null >/dev/null
check "restore does not overwrite without asking" grep -qx 'LOCAL=edit' "$P/acme/shop-app/.env"
vault restore acme/shop-app/.env --version 1 --force >/dev/null
check "--version 1 --force restores version 1"    grep -qx 'API_KEY=one' "$P/acme/shop-app/.env"
check "--force saved the local copy first"        zsh -c "ls -A '$VA/history/acme/shop-app/' | grep -q '^\.env\.pre-restore_'"

mkdir -p "$VA/.state/sync.lock" && echo 99999 > "$VA/.state/sync.lock/pid"
vault sync -q >/dev/null
check "a stale lock from a stopped run is cleared" test ! -d "$VA/.state/sync.lock"

# ---------- secrets folder: master copies and synced project copies ----------
S="$P/_Secrets"; SP="$S/projects/acme/shop-app"; A="$P/acme/shop-app"
mkdir -p "$S/android-signing/shop"
cp "$A/android/key.properties" "$S/android-signing/shop/keystore.properties"
echo 'shared=1' > "$S/android-signing/shop/notes.yaml"
count_files() { find "$P" -type f ! -name .DS_Store | wc -l | tr -d ' ' }
check "check sees key.properties already in _Secrets" zsh -c "zsh '$V' check | grep -q 'acme/shop-app/android/key.properties  =  _Secrets/android-signing/shop/keystore.properties'"
check "check lists the keystore outside _Secrets" zsh -c "zsh '$V' check | grep -A2 'Signing keys' | grep -q 'upload.jks'"
before=$(count_files)
vault adopt acme/shop-app --dry-run >/dev/null
check "adopt --dry-run changes nothing"           test ! -e "$S/pairs.txt" -a "$(count_files)" -eq "$before"
vault adopt acme/shop-app >/dev/null
check "adopt makes a new master for .env"         cmp -s "$A/.env" "$SP/.env"
check "adopt makes a new master for the keystore" cmp -s "$A/android/app/upload.jks" "$SP/android/app/upload.jks"
check "an identical file pairs with the existing master" grep -qx 'android-signing/shop/keystore.properties -> acme/shop-app/android/key.properties' "$S/pairs.txt"
check "no second master for the paired file"      test ! -e "$SP/android/key.properties"
check "the master gets the file's old versions"   zsh -c "ls -A '$VA/history/_Secrets/projects/acme/shop-app/' | grep -q '^\.env\.v1_'"
check "the project's own history is kept"         zsh -c "ls -A '$VA/history/acme/shop-app/' | grep -q '^\.env\.v1_'"
check "masters are backed up right away"          test -f "$VA/current/_Secrets/projects/acme/shop-app/.env"
check "check shows every pair in sync"            zsh -c "zsh '$V' check | grep -q '3 of 3 in sync'"

echo 'API_KEY=from-project' > "$A/.env"; vault sync -q >/dev/null
check "a project edit updates the master"         grep -qx 'API_KEY=from-project' "$SP/.env"
sleep 1; echo 'API_KEY=from-master' > "$SP/.env"; vault sync -q >/dev/null
check "a master edit updates the project copy"    grep -qx 'API_KEY=from-master' "$A/.env"
echo 'storePassword=y' > "$S/android-signing/shop/keystore.properties"; vault sync -q >/dev/null
check "a shared master updates its project copy"  grep -qx 'storePassword=y' "$A/android/key.properties"

echo 'API_KEY=project-side' > "$A/.env"; echo 'API_KEY=master-side' > "$SP/.env"
vault sync -q >/dev/null 2>&1
check "a conflict leaves the project copy alone"  grep -qx 'API_KEY=project-side' "$A/.env"
check "a conflict leaves the master alone"        grep -qx 'API_KEY=master-side' "$SP/.env"
check "check reports the conflict"                zsh -c "zsh '$V' check | grep -q CONFLICT"
vault resolve acme/shop-app/.env --keep master >/dev/null
check "resolve --keep master writes the project"  grep -qx 'API_KEY=master-side' "$A/.env"
check "the losing side is kept in the vault"      zsh -c "grep -rqx 'API_KEY=project-side' '$VA/current' '$VA/history'"

rm "$A/.env"; vault sync -q >/dev/null
check "a deleted project copy comes back"         grep -qx 'API_KEY=master-side' "$A/.env"
rm "$SP/.env"; vault sync -q >/dev/null
check "a deleted master comes back from the copy" grep -qx 'API_KEY=master-side' "$SP/.env"

# The window's editor saves through vault _write.
echo 'API_KEY=typed-but-not-synced' > "$A/.env"
echo 'API_KEY=edited-in-window' > "$T/edit.tmp"
vault _write acme/shop-app/.env "$T/edit.tmp" >/dev/null
check "an edit is written to the project file"    grep -qx 'API_KEY=edited-in-window' "$A/.env"
check "an edit to a copy updates its master"      grep -qx 'API_KEY=edited-in-window' "$SP/.env"
check "the content before the edit is kept"       zsh -c "grep -rqx 'API_KEY=typed-but-not-synced' '$VA/history/acme/shop-app/'"

cp "$A/.env" "$A/.env.local"; echo 'OTHER=1' > "$S/android-signing/shop/other.env"
vault pair android-signing/shop/other.env acme/shop-app/.env.local >/dev/null 2>&1
check "pair refuses differing files without --keep" zsh -c "! grep -q 'acme/shop-app/.env.local' '$S/pairs.txt'"
vault pair android-signing/shop/other.env acme/shop-app/.env.local --keep master >/dev/null
check "pair --keep master writes the project file" grep -qx 'OTHER=1' "$A/.env.local"
vault unpair acme/shop-app/.env.local >/dev/null
check "unpair removes only the pair"              zsh -c "! grep -q '.env.local' '$S/pairs.txt' && test -f '$A/.env.local' -a -f '$S/android-signing/shop/other.env'"
check "comments in pairs.txt are kept"            grep -q '^# master' "$S/pairs.txt"
mv "$S/pairs.txt" "$S/links.txt"; mv "$VA/.state/pairs.tsv" "$VA/.state/links.tsv"
check "an old links.txt is renamed and still works" zsh -c "zsh '$V' check | grep -q '3 of 3 in sync' && test -f '$S/pairs.txt' -a ! -e '$S/links.txt'"
check "vault link still works as the old name of pair" zsh -c "zsh '$V' link 2>&1 | grep -q 'usage: vault pair'"
check "no secret was ever deleted"                test "$(count_files)" -ge "$before"

# A temporary git worktree: copies of the main checkout's files are skipped,
# its own files are kept; once it is gone, forget clears it from the lists.
G="$P/acme/web"; W="$P/acme/web-wt"
mkdir -p "$G" && (cd "$G" && git init -q && echo x > README.md && git add -A && git -c user.email=t@t -c user.name=t commit -qm init)
echo 'WEB=1' > "$G/.env"; git -C "$G" worktree add -q -b wt "$W"
cp "$G/.env" "$W/.env"; echo 'ONLY_IN_WT=1' > "$W/.env.local"
vault sync -q >/dev/null
check "a worktree's copy of a main file is skipped" test ! -e "$VA/current/acme/web-wt/.env"
check "a worktree's own file is backed up"        test -f "$VA/current/acme/web-wt/.env.local"
git -C "$G" worktree remove --force "$W"; vault sync -q >/dev/null
check "status shows it missing once it is gone"   zsh -c "zsh '$V' status | grep -q 'MISSING.*web-wt/.env.local'"
vault forget acme/web-wt >/dev/null
check "forget takes it out of the lists"          zsh -c "! zsh '$V' status | grep -q 'web-wt'"
check "forget keeps it in history"                zsh -c "ls -A '$VA/history/acme/web-wt/' | grep -q '^\.env\.local\.forgotten_'"
vault forget notes/credentials.json >/dev/null
check "forget keeps a file the project still has" test -f "$VA/current/notes/credentials.json"
vault unforget acme/web-wt >/dev/null
check "unforget brings it back"                   grep -qx 'ONLY_IN_WT=1' "$VA/current/acme/web-wt/.env.local"

# Encrypted copy, with a throwaway keychain and password.
TP=$(openssl rand -hex 16)
security create-keychain -p "$TP" "$KC" && security unlock-keychain -p "$TP" "$KC" \
  && security add-generic-password -s "Project Vault backup" -a "$USER" -w "$TP" "$KC"
printf 'DEST=%s\nKEEP=2\n' "$T/offsite" > "$VA/offsite.conf"
vault offsite >/dev/null
dmg=( "$T"/offsite/ProjectVault-*.dmg(N) )
check "vault offsite makes one .dmg"              test ${#dmg} -eq 1
check "the .dmg is encrypted"                     zsh -c "hdiutil isencrypted '${dmg[1]}' | grep -q 'encrypted: YES'"
mkdir -p "$T/m"
check "a wrong password does not open it"         zsh -c "! printf wrong | hdiutil attach -quiet -nobrowse -readonly -stdinpass -mountpoint '$T/m' '${dmg[1]}'"
check "the right password opens it"               zsh -c "printf '%s' '$TP' | hdiutil attach -quiet -nobrowse -readonly -stdinpass -mountpoint '$T/m' '${dmg[1]}' && test -f '$T/m/_ProjectVault/current/acme/shop-app/.env' && hdiutil detach -quiet '$T/m'"
enc=( "$T"/offsite/ProjectVault-*.tar.gz.enc(N) )
ENC=( enc -d -aes-256-cbc -pbkdf2 -iter 600000 -md sha256 -pass stdin -in "${enc[1]}" )
check "a Windows/Linux .tar.gz.enc is made too"   test ${#enc} -eq 1
check "it starts with OpenSSL's Salted__ header"  zsh -c "head -c 8 '${enc[1]}' | grep -q Salted__"
check "the right password opens it (LibreSSL)"    zsh -c "printf '%s\n' '$TP' | /usr/bin/openssl ${ENC[*]} | tar -tzf - | grep -q '_ProjectVault/current/acme/shop-app/.env'"
check "a wrong password does not open it"         zsh -c "! printf 'wrong\n' | /usr/bin/openssl ${ENC[*]} -out /dev/null"
OSSL3=/opt/homebrew/opt/openssl@3/bin/openssl
if [[ -x $OSSL3 ]]; then
  check "OpenSSL 3 (as in Git for Windows) opens it" zsh -c "printf '%s\n' '$TP' | $OSSL3 ${ENC[*]} | tar -tzf - | grep -q 'HOW TO RESTORE.txt'"
  # Exactly what tools/restore-windows.ps1 runs: password in an environment variable.
  mkdir -p "$T/win"
  check "the Windows script's OpenSSL command works" zsh -c "PV_BACKUP_PASSWORD='$TP' $OSSL3 enc -d -aes-256-cbc -pbkdf2 -iter 600000 -md sha256 -pass env:PV_BACKUP_PASSWORD -in '${enc[1]}' -out '$T/win/x.tar.gz' && tar -xzf '$T/win/x.tar.gz' -C '$T/win' && test -f '$T/win/_ProjectVault/current/acme/shop-app/.env'"
fi
check "the archive has no Mac-only ._ files"      zsh -c "! (printf '%s\n' '$TP' | /usr/bin/openssl ${ENC[*]} | tar -tzf - | grep -q '/\._')"
check "README-RESTORE.txt is next to the copies"  grep -q 'restore-windows.ps1' "$T/offsite/README-RESTORE.txt"
for i in 1 2; do sleep 1; vault offsite >/dev/null; done
dmg=( "$T"/offsite/ProjectVault-*.dmg(N) ); enc=( "$T"/offsite/ProjectVault-*.tar.gz.enc(N) )
check "only KEEP=2 copies of each kind are kept"  test ${#dmg} -eq 2 -a ${#enc} -eq 2

# Recover: lose part of the vault, then bring it back from an encrypted copy.
rm -rf "$VA/history/acme/shop-app"; rm -f "$VA/current/acme/shop-app/android/key.properties"
echo 'API_KEY=vault-differs' > "$VA/current/acme/shop-app/.env"
vault recover "${enc[1]}" >/dev/null
check "recover brings back a missing file"        test -f "$VA/current/acme/shop-app/android/key.properties"
check "recover brings back older versions"        zsh -c "ls -A '$VA/history/acme/shop-app/' | grep -q '^\.env\.v1_'"
check "recover keeps the copy's differing file"   zsh -c "ls -A '$VA/history/acme/shop-app/' | grep -q '^\.env\.recovered_'"
check "recover never throws away the vault's copy" zsh -c "grep -rqx 'API_KEY=vault-differs' '$VA/current' '$VA/history'"

# Cloud folder set up and removed without questions (as the window does it).
vault offsite remove >/dev/null
check "offsite remove turns cloud copies off"     zsh -c "! grep -q '^DEST=' '$VA/offsite.conf'"
mkdir -p "$T/offsite2"; vault offsite setup "$T/offsite2" >/dev/null
check "offsite setup <folder> needs no questions" zsh -c "ls '$T/offsite2' | grep -q '\.tar\.gz\.enc$'"

# A USB drive: an ExFAT disk image mounted outside /Volumes stands in for one.
hdiutil create -quiet -size 40m -fs ExFAT -volname PVSMOKE "$T/usb.dmg"
mkdir -p "$T/usb"
if hdiutil attach -quiet -nobrowse -mountpoint "$T/usb" "$T/usb.dmg"; then
  uuid=$(diskutil info -plist "$T/usb" | plutil -extract VolumeUUID raw -o - -)
  printf 'USB_UUID=%s\nUSB_NAME=PVSMOKE\n' "$uuid" >> "$VA/offsite.conf"
  vault sync -q >/dev/null
  usbc=( "$T"/usb/"ProjectVault Backups"/ProjectVault-*(N) )
  check "plugging in the USB drive makes a copy"  test ${#usbc} -eq 2
  check "no hidden ._ files left on the drive"    zsh -c "! ls -A '$T/usb' '$T/usb/ProjectVault Backups' | grep -q '^\._'"
  check "vault usb status sees the drive"         zsh -c "zsh '$V' usb status | grep -q 'plugged in'"
  vault sync -q >/dev/null
  usbc=( "$T"/usb/"ProjectVault Backups"/ProjectVault-*(N) )
  check "no new USB copy when nothing changed"    test ${#usbc} -eq 2
  sleep 1; echo 'API_KEY=four' > "$P/acme/shop-app/.env"; vault sync -q >/dev/null
  usbc=( "$T"/usb/"ProjectVault Backups"/ProjectVault-*(N) )
  check "a change makes a new USB copy"           test ${#usbc} -eq 4
  hdiutil detach -quiet "$T/usb" || hdiutil detach -quiet -force "$T/usb"
  check "unplugged: status says not plugged in"   zsh -c "zsh '$V' usb status | grep -q 'not plugged in'"
else
  print -P "  %F{yellow}skip%f  could not mount a test USB image"
fi

print
if (( failed )); then print -P "%F{red}$failed failed%f, $pass passed"; exit 1; fi
print -P "%F{green}all $pass checks passed%f"
