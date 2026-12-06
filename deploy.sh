#!/usr/bin/env bash
# 一鍵部署到遠端主機。
#
#   ./deploy.sh                       部署第一套（建置新版、換上線）
#   ./deploy.sh --status              只看主機上第一套目前的狀態，不做任何更動
#   ./deploy.sh --instance b [--status]  部署（或只看）另開的一套 b。它有自己的映像、容器與主機資料夾，
#                                     本機的金鑰與設定放在 instances/b/；兩套互不影響，各自部署。
#
# 這是客服中轉監督版的部署腳本。名稱一律以 kfm- 開頭，和同一台主機上的客服中轉原版（kf- 開頭）分開：
# 部署監督版不會碰客服中轉原版的任何容器、映像與主機資料夾。
#
# 主機上每一套有兩個容器（以下是第一套的名稱；另一套的名稱多了它的名字，例如 kfm-b-relay）：
#   kfm-relay    客服機器人們。裡面由「行程管理」替每一隻機器人各開一個程式。
#   kfm-manager  管理機器人（只給業主用）。和客服機器人分開，客服機器人的程式讀不到它的金鑰。
#
# 流程：本機檢查與測試 → 上傳程式並在主機上建置映像 → 上傳設定與金鑰 → 在新映像內再跑一次測試、
#       並確認新版讀得懂主機上現有的資料 → 換上新的容器，等原本在跑的機器人都回來。
#       新版起不來時會自動換回上一版。一旦開始換容器，主機那一端就不受連線影響：連線中途斷了，
#       它也會自己跑到「成功」或「換回上一版」。
# 只會動到主機上這一套的映像（第一套是 kfm-relay-bot）、這一套的兩個容器，
# 還有這一套的主機資料夾（第一套是 /srv/kfm-relay-bot），不會碰主機上的其他服務，也不會碰另一套。
# 整個過程只連線主機三次（每次都要經 密碼管理工具 授權）。
#
# 誰說了算：
#   客服機器人的金鑰：以主機為準。業主會在 Telegram 裡自己新增、換金鑰，所以這裡只把「主機上還沒有」的代號送上去，
#                     已經存在的一律不覆蓋。
#   管理機器人的金鑰、共用設定 shared.env：以這台電腦為準。本機有就送上去蓋掉主機的；本機沒有就沿用主機上的。
# 資料：每隻機器人的資料庫在主機的 /srv/kfm-relay-bot/bots/<代號>/data，重新部署不會被覆蓋；
#       每次更換容器前會自動備份一份到 data/backups/（不會自動刪除舊備份）。
#       每日打包的對話紀錄在主機的 /srv/kfm-relay-bot/archive，重新部署不會動到（過期的由程式自己刪）。
# 映像：:latest 是最近一次建置的；:prev（上一版）是「最近一次更換容器之前，線上的容器實際在用的那一個」。
#       部署被關卡擋下時 :prev 不會動；映像沒有變動（只改設定或金鑰）時也不會動，真正的上一版才留得住。
#       啟動容器一律用記下的映像編號，不用名稱：這次要換上的映像在過關卡之前就記下編號（兩道關卡與新容器都用它），
#       換回上一版用的是更換前線上在跑的那一個的編號。所以一次部署還在進行時又建置了一次（例如斷線後改了程式馬上重新部署），
#       先前那一次裝上線、換回的，仍是它自己記下的那一個；:latest 與 :prev 這兩個名稱只用來留住映像、方便人看。
# 紀錄：被換下來那一版的紀錄存在主機的 logs/*.previous.log，沒有正常起來的新版存在 logs/*.failed.log；
#       最近一次換容器的過程（和畫面上看到的一樣，頭尾各多一行時間，最後一行帶結束代碼）存在 logs/deploy.log。各只留最近一份。
set -euo pipefail

HOST="${DEPLOY_HOST:-your-server}"
RUN_UID=10003
# 要放進映像的檔案要明列。bots/、manager/（金鑰）與 shared.env 永遠不進映像。
FILES=(Dockerfile requirements.txt shared.env.example bot.py manager.py supervisor.py archive.py config.py db.py guard.py texts.py query.py botctl.py tests)

cd "$(dirname "$0")"

usage="用法：./deploy.sh [--instance 名稱] [--status]"
INSTANCE=""
STATUS=""
while [ $# -gt 0 ]; do
  case "$1" in
    --status) STATUS=1 ;;
    --instance)
      [ $# -ge 2 ] || { echo "${usage}"; exit 1; }
      INSTANCE="$2"
      shift
      ;;
    *) echo "${usage}"; exit 1 ;;
  esac
  shift
done

# 哪一套。不給 --instance 就是第一套：名稱與位置和原本完全一樣。
# 另開的一套（例如 --instance b）的映像、容器、主機資料夾都帶著它的名稱，本機的金鑰與設定在 instances/<名稱>/：
# 部署它時，主機上第一套的映像、容器與資料夾一律不碰（反過來也一樣）。
# CTL 是交給 botctl.py 的參數，讓它讀寫的是同一套的金鑰。
if [ -z "${INSTANCE}" ]; then
  IMAGE="kfm-relay-bot"
  RELAY_NAME="kfm-relay"
  MANAGER_NAME="kfm-manager"
  LOCAL="."
  CTL=()
else
  # 名稱會變成映像、容器與主機資料夾名稱的一部分；規則要和 botctl.py 的 INSTANCE_PATTERN、RESERVED_INSTANCES 一致（測試會檢查）
  if ! [[ "${INSTANCE}" =~ ^[a-z][a-z0-9]{0,9}$ ]] || [ "${INSTANCE}" = "relay" ] || [ "${INSTANCE}" = "manager" ]; then
    echo "套的名稱只能用小寫英文開頭、接小寫英文或數字，最長 10 個字（relay、manager 保留不用），例如 b。"
    exit 1
  fi
  IMAGE="kfm-${INSTANCE}-relay-bot"
  RELAY_NAME="kfm-${INSTANCE}-relay"
  MANAGER_NAME="kfm-${INSTANCE}-manager"
  LOCAL="instances/${INSTANCE}"
  CTL=(--instance "${INSTANCE}")
  if [ ! -d "${LOCAL}" ]; then
    echo "本機沒有 ${LOCAL}/：先用 ./botctl --instance ${INSTANCE} manager 放入這一套的管理機器人。"
    exit 1
  fi
fi
REMOTE_DIR="/srv/${IMAGE}"

if [ -n "${STATUS}" ]; then
  ssh "${HOST}" "docker ps --all --filter 'label=app=${IMAGE}' --format '{{.Names}}　{{.Status}}'; \
    echo '---- 客服機器人 ----'; docker exec '${RELAY_NAME}' python supervisor.py --status || true; \
    echo '---- 管理機器人 ----'; docker exec '${MANAGER_NAME}' python manager.py --status || true"
  exit 0
fi

echo "==> 1/5 本機檢查與測試"
[ -z "${INSTANCE}" ] || echo "這次部署的是另開的一套：${INSTANCE}（主機的 ${REMOTE_DIR}；本機的金鑰與設定在 ${LOCAL}/）"
# 本機有金鑰檔的話，檢查格式與權限（不連網，也不會把金鑰印出來）。本機一把金鑰都沒有也可以部署：
# 客服機器人的金鑰以主機為準。
if [ -f "${LOCAL}/manager/token" ] || [ -n "$(python3 botctl.py ${CTL[@]+"${CTL[@]}"} list --names)" ]; then
  python3 botctl.py ${CTL[@]+"${CTL[@]}"} check
fi
if ! out=$(.venv/bin/python -m unittest -q 2>&1); then
  echo "${out}" | tail -40
  echo "本機測試失敗，已停止部署。"
  exit 1
fi
echo "${out}" | tail -3
# 測試本體檢查：會進版本控管的檔案不可含機密、出口閘門的白名單沒有被悄悄放寬…等
if ! out=$(.venv/bin/python -m unittest discover -s meta-tests -q 2>&1); then
  echo "${out}" | tail -40
  echo "測試本體檢查沒過，已停止部署。"
  exit 1
fi

echo "==> 2/5 上傳程式並在主機上建置映像（主機：${HOST}）"
# 這裡只建置，不動上一版（:prev）：這時候還沒過第 4 步的兩道關卡，建好的映像還不一定會上線。
# 上一版由第 5 步在真的要換容器之前，依「線上的容器實際在用的映像」來標。
COPYFILE_DISABLE=1 tar --no-xattrs --exclude '__pycache__' -czf - "${FILES[@]}" |
  ssh "${HOST}" "mkdir -p '${REMOTE_DIR}' \
    && docker build --quiet --label 'app=${IMAGE}' --tag '${IMAGE}:latest' -"

echo "==> 3/5 上傳設定與金鑰"
# 一次串流送到主機的暫存區，內容不經過任何指令列參數；要不要採用由主機那一端依上面的規則決定。
# 本機的資料庫（bots/<代號>/data）不上傳。位置都是相對於這一套的本機資料夾（LOCAL），在主機上放進同樣的位置。
# 認領碼（manager/claim_code）和管理機器人的金鑰一樣以本機為準：重新產生一組，下次部署就換上新的。
UPLOADS=()
[ -f "${LOCAL}/shared.env" ] && UPLOADS+=(shared.env)
for file in manager/token manager/bot.json manager/claim_code; do
  [ -f "${LOCAL}/${file}" ] && UPLOADS+=("${file}")
done
while IFS= read -r slot; do
  [ -n "${slot}" ] || continue
  for file in token bind_code bot.json; do
    [ -f "${LOCAL}/bots/${slot}/${file}" ] && UPLOADS+=("bots/${slot}/${file}")
  done
done < <(python3 botctl.py ${CTL[@]+"${CTL[@]}"} list --names)
if [ ${#UPLOADS[@]} -gt 0 ]; then
  COPYFILE_DISABLE=1 tar --no-xattrs -C "${LOCAL}" -cf - "${UPLOADS[@]}" |
    ssh "${HOST}" "umask 077 && mkdir -p '${REMOTE_DIR}/incoming' && tar -xf - -C '${REMOTE_DIR}/incoming' --no-same-owner"
else
  echo "本機沒有要上傳的設定或金鑰，沿用主機上的。"
fi

# 這次連線的結束代碼要自己接住（所以先關掉「指令失敗就停」）：255 代表連線本身出了問題，最後要多說明幾句
set +e
ssh "${HOST}" IMAGE="${IMAGE}" RELAY_NAME="${RELAY_NAME}" MANAGER_NAME="${MANAGER_NAME}" \
  REMOTE_DIR="${REMOTE_DIR}" RUN_UID="${RUN_UID}" bash -s <<'REMOTE'
set -euo pipefail
cd "${REMOTE_DIR}"
mkdir -p bots manager/data logs archive

only_one_at_a_time() {  # 同一時間只能有一次部署在主機上動手；輪不到就停在這裡，設定、金鑰與容器都不動
  # 換容器那一步一旦開始，連線斷了也會繼續跑（見 replace_containers）。這時候若又部署一次，兩邊會同時換同一組容器、
  # 互相把對方的停掉。所以在動任何東西之前（連暫存區都還沒搬）就先確定沒有別的部署還在跑。
  # 鎖掛在 logs/deploy.lock 上，由 9 號握著，一路握到這段腳本結束：握著它的程序全部結束（不管是怎麼結束的）鎖就自動放開，
  # 不會留下要人工清除的東西。
  # 被擋下的這一次在更前面的連線已經建好映像、:latest 已經指向它；還在跑的那一次不受影響，因為它認的是自己記下的映像編號。
  exec 9>> logs/deploy.lock
  busy=0
  python3 -c '
import fcntl, sys

try:
    fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    sys.exit(3)
' || busy=$?
  if [ "${busy}" -eq 3 ]; then
    echo "主機上另一次部署還沒結束（它若已經開始換容器，就不受連線影響，會自己跑完）。這一次沒有動線上的容器、設定與金鑰。"
    echo "等它結束再部署。換容器的進度看主機的 ${REMOTE_DIR}/logs/deploy.log：最後一行出現「到這裡結束」就是跑完了。"
    exit 1
  elif [ "${busy}" -ne 0 ]; then
    echo "沒辦法確認主機上有沒有另一次部署還在跑（logs/deploy.lock 鎖不了），已停止部署；線上的容器、設定與金鑰都沒有被更動。"
    exit 1
  fi
}
only_one_at_a_time

# ---------- 把暫存區的東西依規則搬到位 ----------
if [ -d incoming ]; then
  if [ -f incoming/shared.env ]; then
    mv -f incoming/shared.env shared.env
    echo "共用設定：採用這次上傳的。"
  fi
  for file in token bot.json claim_code; do
    [ -f "incoming/manager/${file}" ] && mv -f "incoming/manager/${file}" "manager/${file}"
  done
  for dir in incoming/bots/*/; do
    [ -d "${dir}" ] || continue
    slot="$(basename "${dir}")"
    if [ -f "bots/${slot}/token" ]; then
      echo "${slot}：主機上已經有了，沿用主機上的金鑰（沒有覆蓋）。"
      # 主機上的機器人缺基本資料檔（名稱、帳號，不是機密）時，用這次上傳的補上；有就不動
      if [ ! -f "bots/${slot}/bot.json" ] && [ -f "${dir}bot.json" ]; then
        mv "${dir}bot.json" "bots/${slot}/bot.json"
      fi
    elif [ -f "${dir}token" ]; then
      mkdir -p "bots/${slot}"
      for file in bot.json bind_code token; do
        [ -f "${dir}${file}" ] && mv -f "${dir}${file}" "bots/${slot}/${file}"
      done
      echo "${slot}：新加入。"
    fi
  done
  # 暫存區用完就清掉（只清這個資料夾裡的東西）
  find incoming -type f -delete
  find incoming -depth -type d -empty -delete
fi
[ -f shared.env ] || echo "注意：主機上沒有共用設定 shared.env，全部使用預設值（沒有業主、沒有鎖定後台群組）。"

fix_owner() {
  # 容器裡的程式以編號 ${RUN_UID} 的身分執行，要讀寫這些檔案
  chown -R "${RUN_UID}:${RUN_UID}" bots manager archive
  chmod 700 bots manager manager/data archive
  find bots manager -type f \( -name token -o -name bind_code -o -name claim_code \) -exec chmod 600 {} +
  if [ -f shared.env ]; then
    chown "${RUN_UID}:${RUN_UID}" shared.env
    chmod 600 shared.env
  fi
}
fix_owner

shared=()
[ -f shared.env ] && shared=(-v "${REMOTE_DIR}/shared.env:/app/shared.env:ro")
harden=(--restart unless-stopped --stop-timeout 60 --read-only --tmpfs /tmp --cap-drop ALL --security-opt no-new-privileges)

run_relay() {  # 參數：映像的編號（新版是 new_image，換回時是更換前線上在跑的那一個）。不給名稱：名稱隨時可能被別次部署指到別處
  docker run -d --name "${RELAY_NAME}" --label "app=${IMAGE}" --label "role=relay" "${harden[@]}" \
    --memory 2g --pids-limit 512 --log-opt max-size=20m --log-opt max-file=5 \
    -v "${REMOTE_DIR}/bots:/app/bots" -v "${REMOTE_DIR}/archive:/app/archive" ${shared[@]+"${shared[@]}"} \
    "$1" python supervisor.py >/dev/null
}

run_manager() {  # 參數：同 run_relay
  [ -f manager/token ] || return 0
  docker run -d --name "${MANAGER_NAME}" --label "app=${IMAGE}" --label "role=manager" "${harden[@]}" \
    --memory 256m --pids-limit 64 --log-opt max-size=10m --log-opt max-file=3 \
    -v "${REMOTE_DIR}/bots:/app/bots" -v "${REMOTE_DIR}/manager:/app/manager" ${shared[@]+"${shared[@]}"} \
    "$1" python manager.py >/dev/null
}

save_log() {  # 參數：容器名稱、要存成哪個檔案（只保留最近這一份）
  # 讀得到、而且有內容才換掉先前存的那一份：沒有這個容器、或容器從來沒有啟動過（紀錄是空的）時，
  # 不會留下只有錯誤訊息的檔案，也不會蓋掉上一次存的。
  if docker logs "${1}" > "${2}.tmp" 2>&1 && [ -s "${2}.tmp" ]; then
    mv -f "${2}.tmp" "${2}" || true
  else
    rm -f "${2}.tmp" || true
  fi
}

stop_new() {  # 正常停止並移除這一套的兩個容器（讓機器人把手上已經收下的訊息處理完，最多等 60 秒）
  # 參數：紀錄要存成哪一份。previous＝被換下來的上一版；failed＝沒有正常起來的新版
  for name in "${MANAGER_NAME}" "${RELAY_NAME}"; do
    docker stop -t 60 "${name}" >/dev/null 2>&1 || true
    # 容器一移除，它的紀錄就看不到了。排在停止之後、移除之前，才存得到它結束時寫的那幾行
    save_log "${name}" "logs/${name##*-}.${1}.log"
    docker rm "${name}" >/dev/null 2>&1 || true
  done
}

short() {  # 映像編號的前 12 碼（和 docker images 顯示的一樣）
  local id="${1#sha256:}"
  echo "${id:0:12}"
}

keep_output() {  # 參數：要存成哪個檔案。只給第 5 步用：把它的輸出原樣寫進主機上的檔案，同時送回連線的那一端
  # 連線那一端不在了、甚至檔案寫不進去，都照樣讀到最後：這裡要是先停下來，第 5 步下一次輸出就沒有人接收，
  # 腳本會跟著停在半路。哪一邊寫不進去就不再試那一邊，另一邊照常。先寫檔案，再送回連線那一端。
  # 用 python（備份資料庫那一段已經在用）而不用 tee 或 bash 的迴圈：送不出去之後各家 tee 的做法不一樣；
  # bash 的迴圈在 3.2 版實測會把每一行在檔案裡寫兩次。python 在主機上和本機演練時是同一套行為。
  # 下面這一小段刻意只用英文與數字：它是當成參數交給 python 的，主機沒有設定語系時，舊版的 python 讀不了參數裡的中文。
  # 沒有改成「腳本直接寫檔、另外找程式轉送」：那樣磁碟一滿，腳本的輸出就失敗、停在半路，而這一步途中正好會存大份的紀錄。
  # 已知的前提：送回連線那一端的寫入會等對方收。連線卡住卻沒有關掉時，要積壓好幾百 KB 才會等住；
  # 這一步的輸出只有幾 KB（紀錄只印最後 30 與 15 行），所以沒有另外處理。
  exec 9>&-  # 鎖只代表「部署的腳本還在跑」，轉送的這一頭不握著
  local note code
  python3 -c '
import os, sys

outputs = [1]
try:
    outputs.insert(0, os.open(sys.argv[1], os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644))
except OSError:
    pass
while True:
    try:
        data = os.read(0, 65536)
    except OSError:
        break
    if not data:
        break
    for fd in list(outputs):
        rest = data
        try:
            while rest:
                rest = rest[os.write(fd, rest):]
        except OSError:
            outputs.remove(fd)
' "${1}" || {
    # 轉送的程式不是讀到結尾才結束的（被結束了，或根本起不來）：由 cat 接手，把剩下的輸出寫進檔案，腳本才不會停在半路。
    # 之後的輸出畫面上就看不到了，所以先說一聲。
    note="注意：負責把輸出送回來的程式中途結束了，之後的輸出只留在主機的 ${1}。"
    echo "${note}" >> "${1}" || true
    # 連線那一端可能已經不在了。放在子程序裡印：bash 3.2 寫不出去時會把這一句留在緩衝區，混進後面寫檔的內容
    ( echo "${note}" ) 2>/dev/null || true
    cat >> "${1}" || cat > /dev/null || true
  }
  # 讀到結尾＝第 5 步的腳本已經結束（它那一頭都關上了）。它結束時會把結束代碼留在旁邊的小檔裡（見 replace_containers）
  code="不明，腳本可能是被強制結束的"
  if [ -s "${1%.log}.code" ]; then
    code="$(cat "${1%.log}.code")"
  fi
  rm -f "${1%.log}.code" || true
  echo "（主機端的腳本到這裡結束，結束代碼 ${code}：$(date -u '+%Y-%m-%d %H:%M:%S') UTC）" >> "${1}" || true
}

echo "==> 4/5 在新映像內測試，並確認新版讀得懂主機上的資料"
# 這次要換上的映像：現在就記下編號。下面兩道關卡、第 5 步啟動新容器都用這個編號，送到主機的這一段只在這裡看一次 :latest。
# 之後就算有人又建置了一次、:latest 被指到別的映像，這次測的和裝上線的仍然是同一個。
new_image="$(docker image inspect -f '{{.Id}}' "${IMAGE}:latest")"
if ! out=$(docker run --rm --network none "${new_image}" python -m unittest -q 2>&1); then
  echo "${out}" | tail -40
  echo "映像內測試失敗，已停止部署；線上的容器沒有被更動。"
  exit 1
fi
echo "${out}" | tail -3
if ! out=$(docker run --rm --network none -v "${REMOTE_DIR}/bots:/app/bots:ro" -v "${REMOTE_DIR}/manager:/app/manager:ro" \
    ${shared[@]+"${shared[@]}"} "${new_image}" python supervisor.py --plan 2>&1); then
  echo "${out}"
  echo "新版讀不懂主機上的設定，已停止部署；線上的容器沒有被更動。"
  exit 1
fi
echo "${out}"

# ---------- 第 5 步：一旦開始就要跑完，不論連線還在不在 ----------
# 這段腳本是經由沒有終端機的連線送過來執行的。連線中途斷了，主機這一端下一次輸出就沒有人接收，腳本會當場被中止；
# 若剛好停在「舊的已經停了、新的還沒起來」或「新版起不來、還沒換回」，線上就停擺，而且沒有人知道。所以這一步：
#   1. 整段包成函式。bash 是邊讀邊執行的，包起來就得整段讀完才開始；開始之後不必再從連線那一端讀任何東西。
#      腳本若沒有完整送到，這一步一行都不會執行。
#   2. 一開始就不理會連線中斷時可能收到的兩種訊號：HUP＝掛斷；PIPE＝輸出沒有人接收（這一項是多一層保險：
#      輸出已經改道，不會直接寫到連線那一端，轉送的程式自己也不理會它）。
#   3. 輸出（連同錯誤訊息）全部交給 keep_output：寫進主機上的 logs/deploy.log（只留最近一次），同時送回連線那一端，
#      所以連線正常時畫面上看到的和原本一樣（這一步的錯誤訊息因此改和一般輸出走同一條線，先後順序才對得上）。
#   4. 既然斷線之後還會繼續跑，就要擋住「這時候又部署一次」：見最上面的 only_one_at_a_time。
# 前面幾步刻意不這樣保護：連線若在那之前就斷了，腳本會停在下一次輸出，不會在沒有人看著的情況下開始換容器。
replace_containers() {
  # 最後再確認一次連線還在：這一行直接印到連線的那一端，連線這時候已經關掉的話，腳本就停在這裡，不開始換。
  # （網路無聲無息斷掉、主機還不知道時分辨不出來：那種情況會照常換完，過程一樣留在主機上。）
  echo "==> 5/5 換上新的容器"
  # 下面幾行的順序不能換。
  # 先留下過程的開頭（頭尾各一行世界標準時間，事後看得出這份過程是哪一次的、跑完了沒有）；寫不進去就不開始。
  rm -f logs/deploy.code
  { echo "（開始換容器：$(date -u '+%Y-%m-%d %H:%M:%S') UTC）"; echo "==> 5/5 換上新的容器"; } > logs/deploy.log \
    || { echo "主機上寫不了 logs/deploy.log，換容器的過程會沒有地方留，已停止部署；線上的容器沒有被更動。"; exit 1; }
  # 腳本不論怎麼結束，都把結束代碼留在小檔裡，keep_output 會寫進最後一行。這一行只能做這件事：裡面出錯會改掉結束代碼。
  trap 'echo "$?" > logs/deploy.code || true' EXIT
  # 先不理會訊號，再把輸出交出去：keep_output 才會跟著不理會（否則它自己會被掛斷的訊號結束）
  trap '' HUP PIPE
  exec > >(keep_output logs/deploy.log) 2>&1

  echo "主機記憶體（MB）：$(free -m | awk 'NR==2 {print "總共 " $2 "，可用 " $7}')"

  # 記下現在哪些機器人在跑：換完之後它們都要回來才算成功
  must_run=""
  if [ "$(docker inspect -f '{{.State.Running}}' "${RELAY_NAME}" 2>/dev/null || true)" = "true" ]; then
    must_run="$(docker exec "${RELAY_NAME}" python supervisor.py --running 2>/dev/null | tr '\n' ' ' || true)"
  fi
  had_manager="$(docker inspect -f '{{.State.Running}}' "${MANAGER_NAME}" 2>/dev/null || true)"
  must_run="$(echo ${must_run})"  # 去掉多餘的空白
  echo "原本在跑的客服機器人：${must_run:-（沒有）}"

  # 更換前先完整備份每一個資料庫（新版可能會升級資料表結構，這是保險）
  for db in bots/*/data/relay.db manager/data/manager.db; do
    [ -f "${db}" ] || continue
    python3 - "${db}" <<'PY'
import pathlib
import sqlite3
import sys
import time

source = pathlib.Path(sys.argv[1])
(source.parent / "backups").mkdir(exist_ok=True)
target = source.parent / "backups" / (source.stem + "-" + time.strftime("%Y%m%d-%H%M%S") + ".db")
src, dst = sqlite3.connect(source), sqlite3.connect(target)
src.backup(dst)
dst.close()
src.close()
print("資料庫已備份：" + str(target))
PY
  done
  fix_owner  # 備份可能留下屬於管理員的檔案，所以再整理一次權限

  # 上一版（:prev）＝這次更換之前，線上的容器實際在用的那個映像；新版起不來時換回的就是它。
  # 到這裡兩道關卡都過了、真的要換容器了才標：建置時就標的話，部署被關卡擋下後再重試，:prev 會變成沒通過關卡的那個映像。
  # 看的是容器本身用的映像，不是 :latest 這個名稱：部署被擋下、或上一次換回過之後，:latest 指的就不是線上在跑的那一個。
  online_image=""
  for name in "${RELAY_NAME}" "${MANAGER_NAME}"; do
    [ -n "${online_image}" ] || online_image="$(docker inspect -f '{{.Image}}' "${name}" 2>/dev/null || true)"
  done
  fallback=""  # 新版起不來時要啟動回去的映像＝更換前線上在跑的那一個（編號）；空的＝更換前線上沒有這一套的容器，沒有得換
  if [ -z "${online_image}" ]; then
    echo "更換前線上沒有這一套的容器，上一版（:prev）維持原狀。"
  elif [ "${online_image}" = "${new_image}" ]; then
    # 映像沒有變動（只改了設定或金鑰）：不動 :prev，真正的上一版才不會被現役的蓋掉、失去名稱後被清除
    fallback="${online_image}"
    echo "這次的映像和線上在跑的相同（$(short "${new_image}")），上一版（:prev）維持原狀。"
  elif docker tag "${online_image}" "${IMAGE}:prev"; then
    fallback="${online_image}"
    echo "線上在跑的映像（$(short "${online_image}")）已標成上一版（:prev）；這次要換上的是 $(short "${new_image}")。"
  else
    echo "沒辦法把線上在跑的映像標成上一版（:prev），新版起不來時會沒有退路，已停止部署；線上的容器沒有被更動。"
    exit 1
  fi

  stop_new previous
  # 上一次留下來的不算數，都由這一次啟動的程式重寫：管理機器人的近況檔（連上 Telegram 才寫），
  # 以及行程管理替每一隻記的狀態檔。留著的話，下面的檢查可能在新的程式還沒寫之前，就讀到上一次的「運行中」。
  rm -f manager/state.json bots/*/status.json \
    || echo "注意：上一次留下的狀態檔清不掉；這次「等機器人回來」的結果請另外對照紀錄。"

  # 容器建不起來（docker run 本身失敗）也算「新版沒有正常起來」：一樣走下面換回的那一段，
  # 不可以讓腳本停在舊容器已經移除、新的又沒有的狀態。
  started=1
  run_relay "${new_image}" || started=""
  if [ -n "${started}" ]; then
    run_manager "${new_image}" || started=""
  fi

  # 等原本在跑的機器人都回來（真的連上 Telegram 才算），最多等 90 秒
  ok=""
  if [ -n "${started}" ]; then
    for _ in $(seq 45); do
      sleep 2
      relay_state="$(docker inspect -f '{{.State.Running}}/{{.RestartCount}}' "${RELAY_NAME}" 2>/dev/null || true)"
      [ "${relay_state}" = "true/0" ] || continue
      # shellcheck disable=SC2086
      docker exec "${RELAY_NAME}" python supervisor.py --status --require ${must_run} >/dev/null 2>&1 || continue
      if [ -f manager/token ]; then
        manager_state="$(docker inspect -f '{{.State.Running}}/{{.RestartCount}}' "${MANAGER_NAME}" 2>/dev/null || true)"
        # 管理機器人原本就沒在跑的話（第一次放上去），它起不來不擋部署，只在最後回報
        if [ "${had_manager}" = "true" ]; then
          [ "${manager_state}" = "true/0" ] || continue
          docker exec "${MANAGER_NAME}" python manager.py --status >/dev/null 2>&1 || continue
        fi
      fi
      ok=1
      break
    done
  fi

  if [ -z "${ok}" ]; then
    echo "---- 新版沒有正常起來，以下是它的紀錄 ----"
    docker logs --tail 30 "${RELAY_NAME}" 2>&1 || true
    docker logs --tail 15 "${MANAGER_NAME}" 2>&1 || true
    echo "---- 換回上一版 ----"
    stop_new failed  # 新版完整的紀錄另外存成 logs/*.failed.log，不會蓋掉上一版的那一份
    result="線上已換回上一版"
    if [ -z "${fallback}" ]; then
      result="更換前線上沒有這一套的容器，沒有上一版可以換回，目前線上沒有容器在跑"
    elif run_relay "${fallback}" && run_manager "${fallback}"; then
      if [ "${fallback}" != "${new_image}" ]; then
        echo "已用上一版的映像重新啟動。"
      else
        echo "這次的映像和更換前相同，已用同一個映像重新啟動。"
        result="線上已用和更換前相同的映像重新啟動（映像沒有變，原因請往設定、金鑰與連線找）"
      fi
    else
      result="更換前的那一版也啟動不了，線上目前不完整，請立刻用 docker ps --all 確認"
    fi
    echo "部署失敗，${result}。請把上面的紀錄拿去查原因。"
    exit 1
  fi

  # 只清除本專案（帶有標籤）已經沒有名稱、也沒有容器在用的舊映像；線上容器在用的、:latest 與 :prev 指著的都不會被清掉
  docker image prune -f --filter "label=app=${IMAGE}" >/dev/null \
    || echo "注意：清除舊映像沒有成功（不影響這次部署，下次部署會再清）。"

  echo "---- 主機上本專案的容器 ----"
  docker ps --all --filter "label=app=${IMAGE}" --format '{{.Names}}　{{.Status}}'
  echo "---- 客服機器人 ----"
  docker exec "${RELAY_NAME}" python supervisor.py --status || true
  echo "---- 管理機器人 ----"
  if [ -f manager/token ]; then
    docker exec "${MANAGER_NAME}" python manager.py --status || echo "管理機器人還沒連上 Telegram，請看它的紀錄：docker logs --tail 30 ${MANAGER_NAME}"
  else
    echo "主機上沒有管理機器人的金鑰（本機執行 ./botctl manager 放入後再部署）。"
  fi
}

# 一定要像這樣單獨一行呼叫，而且是送到主機這一段的最後一行：
#   放進 if、接上 || 或 &&、前面加 !，函式裡的指令失敗時腳本就不會停下（set -e 在那些寫法裡不作用）；
#   後面若還有指令，就又得靠連線那一端把它送過來，結束代碼也會變成那個指令的。
replace_containers
REMOTE
code=$?
set -e
if [ "${code}" -eq 255 ]; then
  # 主機端腳本自己的結束代碼不會是 255；這是 ssh 回報「連不上，或連線中途斷了」
  echo "和主機的連線沒有正常結束（連不上，或中途斷線），這一端不知道主機上的結果。"
  echo "主機那一端只要開始換容器（第 5 步），就不受斷線影響，會自己跑到「成功」或「換回上一版」，過程存在主機上。連得上之後請查看："
  echo "  ssh ${HOST} cat ${REMOTE_DIR}/logs/deploy.log"
  echo "第一行是開始換容器的時間（世界標準時間）。不是這一次的＝這次還沒開始換；主機若還沒察覺斷線，可能還在做前面的檢查，過一兩分鐘再看一次，沒變才是沒有換。"
  echo "最後一行出現「到這裡結束」才是跑完了，後面的結束代碼 0＝換好了，其他數字＝沒有換成功（看它上面幾行）。"
fi
exit "${code}"
