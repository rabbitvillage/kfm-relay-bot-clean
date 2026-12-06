"""結構檢查：部署腳本裡「放錯位置也不會報錯，卻會讓出問題時的保護悄悄失靈」的步驟。

這些步驟放錯時，語法檢查與平常的部署都照樣通過，要到某一次部署出問題、需要換回上一版時才看得出來。

1. 上一版的映像（:prev）必須是「更換前線上的容器實際在用的那一個」：
   - 第 2 步（建置）不可以動它。那一段是本機組好指令交給 ssh 的，tests/test_deploy.py 演練不到，所以在這裡看。
     2026-10-09 實際發生過：建置前就把 :latest 標成 :prev，部署被關卡擋下後重試，:prev 變成沒通過測試的映像。
   - 整份腳本只有一個地方標它，而且在送到主機執行的那一段裡（演練得到）、兩道關卡之後、停掉任何容器之前。
   - 換回時啟動的是當下記下來的那一個，不是寫死的名稱。
   - 這次要換上的映像在過關卡之前就記下編號：兩道關卡、啟動新容器、用同一個映像重新啟動，都用那個編號，
     送到主機的那一段只有記編號的那一行看 :latest。否則換容器途中有人又建置一次，裝上線的就是還沒過關卡的映像。
2. 被換下來的容器，紀錄要在「停止之後、移除之前」存：太早存看不到它怎麼結束，移除之後就讀不到了。
3. 上一次留下來的狀態檔要在舊容器停止之後、新容器啟動之前清掉：太早清會被還在跑的舊程式寫回來。
4. 第 5 步（換容器）一旦開始就要跑完，不論連線還在不在。2026-10-09 修正前，連線中途斷了它會停在下一次輸出：
   - 整段包在 replace_containers 這個函式裡（bash 邊讀邊執行，包起來才會整段讀完再開始）。
     函式外面只准有兩道關卡用的臨時容器，其他 docker 指令一律不准；外面也只准呼叫列出來的那三個函式。
   - 函式開頭的順序：直接對連線印一行（最後確認連線還在）→ 留下過程的開頭 → 記下「結束時留下結束代碼」
     → 不理會 HUP、PIPE 兩種訊號 → 輸出（連同錯誤訊息）交給 keep_output。
   - 呼叫它的那一行要單獨一行、是送到主機那一段的最後一行：放進 if、接上 || 之類的寫法，函式裡「指令失敗就停」會失效。
   - 交給 python 的那兩小段只能有英文與數字；keep_output 先寫檔案、哪一邊送不出去都不可以停，
     轉送的程式不在了要有人接手，而且它不握鎖。
5. 同一時間只能有一次部署在主機上動手：鎖要在動任何東西之前（連暫存區都還沒搬）就拿，被擋下的那一次什麼都不改。
6. 本機這一端：連線的結束代碼要緊接在送出腳本之後記下來，最後原樣交回去。

實際的行為（標的是哪個映像、換回哪一個、連線斷了有沒有跑完）由 tests/test_deploy.py 用假的 docker 指令演練；
這裡只看演練不到的部分與先後順序。

執行方式：.venv/bin/python -m unittest discover -s meta-tests
"""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = (ROOT / "deploy.sh").read_text(encoding="utf-8")

# 修改前第 2 步交給主機執行的指令：建置前就無條件把現役的標成 :prev（留著確認這裡的檢查真的抓得到）
BUILD_BEFORE_THE_FIX = (
    'ssh "${HOST}" "mkdir -p \'${REMOTE_DIR}\' \\\n'
    "    && { ! docker image inspect '${IMAGE}:latest' >/dev/null 2>&1 || docker tag '${IMAGE}:latest' '${IMAGE}:prev'; } \\\n"
    "    && docker build --quiet --label 'app=${IMAGE}' --tag '${IMAGE}:latest' -\"\n"
)
STOP, SAVE, REMOVE = r"docker stop -t 60 ", r"save_log ", r"docker rm "
RECORD_NEW = """new_image="$(docker image inspect -f '{{.Id}}' "${IMAGE}:latest")\""""  # 記下這次要換上的映像編號
START_NEW = 'run_relay "${new_image}"'  # 啟動新版的客服機器人容器

PROTECTED = "replace_containers"  # 第 5 步所在的函式
PROBE = '  echo "==> 5/5 換上新的容器"'  # 直接印到連線那一端：最後確認連線還在
KEEP_CODE = """  trap 'echo "$?" > logs/deploy.code || true' EXIT"""
IGNORE_SIGNALS = "  trap '' HUP PIPE"
HAND_OVER = "  exec > >(keep_output logs/deploy.log) 2>&1"
# 第 5 步開頭必須依這個順序（註解與空行不算）
PROTECTED_HEAD = [
    "replace_containers() {",
    PROBE,
    "  rm -f logs/deploy.code",
    """  { echo "（開始換容器：$(date -u '+%Y-%m-%d %H:%M:%S') UTC）"; echo "==> 5/5 換上新的容器"; } > logs/deploy.log \\""",
    '    || { echo "主機上寫不了 logs/deploy.log，換容器的過程會沒有地方留，已停止部署；線上的容器沒有被更動。"; exit 1; }',
    KEEP_CODE,
    IGNORE_SIGNALS,
    HAND_OVER,
]
# 送到主機那一段一開始必須依這個順序：鎖要排在動任何東西之前
HOST_SCRIPT_HEAD = ["set -euo pipefail", 'cd "${REMOTE_DIR}"', "mkdir -p bots manager/data logs archive", "only_one_at_a_time"]
# 函式外面（一讀到就執行的地方）只准呼叫這三個函式，只准有這一種 docker 指令
CALLED_OUTSIDE = {"fix_owner", "only_one_at_a_time", PROTECTED}
GATE = "docker run --rm --network none "
# 修改前第 5 步的樣子：直接寫在最外層，沒有任何保護（留著確認這裡的檢查真的抓得到）
STEP_FIVE_BEFORE_THE_FIX = """echo "==> 5/5 換上新的容器"
stop_new previous
run_relay latest || started=""
docker image prune -f --filter "label=app=${IMAGE}" >/dev/null
"""


def without_comments(script: str) -> str:
    """拿掉註解（整行的，以及寫在指令後面的）：註解裡也會提到這些指令，不可以被當成真的步驟。"""
    lines = [line for line in script.splitlines() if not line.lstrip().startswith("#")]
    return "\n".join(re.sub(r"\s+#\s.*$", "", line) for line in lines)


def build_stage(deploy: str) -> str:
    """第 2 步：上傳程式並在主機上建置映像（本機組好指令交給 ssh 的那一段）。"""
    start, end = deploy.find('echo "==> 2/5'), deploy.find('echo "==> 3/5')
    assert 0 <= start < end, "deploy.sh 裡找不到第 2 步（建置映像）"
    return without_comments(deploy[start:end])


def sent_to_host(deploy: str) -> str:
    """送到主機執行的那一段（<<'REMOTE' 到 REMOTE 之間），原樣，連註解在內。"""
    match = re.search(r"<<'REMOTE'\n(.*)\nREMOTE\n", deploy, re.S)
    assert match, "deploy.sh 裡找不到送到主機執行的那一段"
    return match.group(1)


def on_host(deploy: str) -> str:
    """送到主機執行的那一段裡的指令（註解拿掉），也就是 tests/test_deploy.py 演練的範圍。"""
    return without_comments(sent_to_host(deploy))


def replacing(deploy: str) -> str:
    """第 5 步：換上新的容器（兩道關卡都過了之後）。"""
    script = on_host(deploy)
    start = script.find('echo "==> 5/5')
    assert script.find('echo "==> 4/5') < start, "第 5 步要排在第 4 步的兩道關卡之後"
    return script[start:]


def function_body(script: str, name: str) -> str:
    match = re.search(rf"^{name}\(\) \{{.*?^\}}", script, re.M | re.S)
    assert match, f"deploy.sh 裡找不到 {name}"
    return match.group(0)


def position(script: str, text: str) -> int:
    """某一段文字第一次出現的位置；找不到就讓測試失敗，免得「找不到」被當成「排在最前面」。"""
    found = script.find(text)
    assert found >= 0, f"deploy.sh 裡找不到：{text}"
    return found


def statements(script: str) -> list[str]:
    """一行一行的指令，不含空行（註解要先用 without_comments 拿掉）。"""
    return [line for line in script.splitlines() if line.strip()]


def outside_functions(script: str) -> str:
    """不在任何函式裡面的部分：bash 一讀到就會執行的那些行。"""
    rest = re.sub(r"^\w+\(\) \{.*?^\}", "", script, flags=re.M | re.S)
    assert not re.search(r"^\}", rest, re.M), "有函式的結尾沒有對上，這裡的檢查可能看錯範圍"
    return rest


def defined_functions(script: str) -> list[str]:
    return re.findall(r"^(\w+)\(\) \{", script, re.M)


def called_outside_functions(script: str) -> set[str]:
    """腳本自己定義的函式裡，哪些在函式外面被呼叫（一讀到就會執行）。"""
    outside = outside_functions(script)
    return {name for name in defined_functions(script) if re.search(rf"(?<![\w-]){name}(?![\w-])", outside)}


def docker_outside_functions(script: str) -> list[str]:
    """函式外面出現的 docker 指令（每一處從 docker 到指令結尾；用反斜線接到下一行的也算進去）。"""
    return re.findall(r"\bdocker\b[^\n]*", outside_functions(script).replace("\\\n", " "))


def redirections_and_traps(script: str) -> list[str]:
    """整段裡所有改道（exec）與訊號設定（trap），不論寫在一行的哪裡；docker exec 與 find 的 -exec 不算。"""
    return re.findall(r"(?<!docker )(?<![\w-])(?:exec|trap)\b[^\n;]*", script)


def python_snippets(script: str) -> list[str]:
    """當成參數交給 python 的那幾小段程式。"""
    return re.findall(r"python3 -c '\n(.*?)\n'", script, re.S)


def after_sending(deploy: str) -> list[str]:
    """本機這一端：送出主機端腳本之後的那幾行指令。"""
    head, found, tail = deploy.partition("\nREMOTE\n")
    assert found, "deploy.sh 裡找不到送到主機那一段的結尾"
    return statements(without_comments(tail))


def changed(deploy: str, old: str, new: str) -> str:
    """把腳本改壞一處（用來確認檢查抓得到）；要改的地方找不到就讓測試失敗。"""
    assert deploy.count(old) == 1, f"deploy.sh 裡找不到（或不只一處）：{old}"
    return deploy.replace(old, new)


def order_of(script: str, steps: list[str]) -> list[str]:
    """這幾個步驟在腳本裡出現的先後；同一個步驟出現幾次就列幾次。"""
    found = [(match.start(), step) for step in steps for match in re.finditer(re.escape(step), script)]
    return [step for _, step in sorted(found)]


class PreviousImageTest(unittest.TestCase):
    def test_building_the_image_never_touches_prev(self):
        stage = build_stage(DEPLOY)
        self.assertRegex(stage, r"docker build [^\n]*--tag '\$\{IMAGE\}:latest'")
        self.assertNotIn("docker tag", stage, "建置時還沒過關卡，不可以在這裡標上一版")
        self.assertNotIn(":prev", stage)

    def test_the_build_command_only_fills_in_local_values(self):
        # 沒有反斜線的 $ 在本機就會被代換。主機上才查得到的東西要是寫在這裡，會變成空的而且不報錯。
        filled_in_locally = set(re.findall(r"(?<!\\)\$(?:\{[^}]*\}|\w+|\()", build_stage(DEPLOY)))
        self.assertEqual(filled_in_locally - {"${HOST}", "${FILES[@]}"}, {"${IMAGE}", "${REMOTE_DIR}"})

    def test_prev_is_tagged_in_exactly_one_place_after_the_gates_and_before_anything_stops(self):
        tag = 'docker tag "${online_image}" "${IMAGE}:prev"'
        self.assertEqual(re.findall(r"\bdocker tag\b[^\n;]*", without_comments(DEPLOY)), [tag], "只能有這一處在標記映像")
        step = replacing(DEPLOY)
        self.assertNotIn("docker stop", step, "第 5 步停容器一律經過 stop_new（停止之後、移除之前會先存紀錄）")
        self.assertLess(position(step, tag), position(step, "stop_new"), "要在停掉任何容器之前標好；標不成就不可以繼續")

    def test_prev_comes_from_the_running_container_not_from_a_name(self):
        step = replacing(DEPLOY)
        self.assertIn("""online_image="$(docker inspect -f '{{.Image}}' "${name}" 2>/dev/null || true)\"""", step)
        unchanged = step[position(step, 'elif [ "${online_image}" = "${new_image}" ]; then') : position(step, "elif docker tag")]
        self.assertNotIn("docker tag", unchanged, "映像沒有變動時不可以動 :prev")
        self.assertIn('fallback="${online_image}"', unchanged)

    def test_the_rollback_starts_what_was_recorded_not_a_fixed_name(self):
        step = replacing(DEPLOY)
        self.assertIn('run_relay "${fallback}" && run_manager "${fallback}"', step)
        self.assertNotRegex(step, r"run_(relay|manager) prev", "寫死 prev 的話，映像沒有變動的那一次會退到更舊的版本")
        self.assertNotRegex(step, r"docker image inspect \"\$\{IMAGE\}:prev\"", "有沒有 :prev 這個名稱，不代表它是這次更換前在跑的")

    def test_the_new_image_is_recorded_once_before_the_gates_and_used_by_number_from_then_on(self):
        script = on_host(DEPLOY)
        # 送到主機的那一段只在這一行看 :latest，而且排在拿到鎖之後、兩道關卡之前
        self.assertEqual(re.findall(r"^[^\n]*:latest[^\n]*$", script, re.M), [RECORD_NEW])
        self.assertLess(position(script, "\nonly_one_at_a_time\n"), position(script, RECORD_NEW))
        gates = docker_outside_functions(script)[1:]
        self.assertEqual(len(gates), 2)
        for gate in gates:
            self.assertIn('"${new_image}" python ', gate, "關卡測的要是記下的那個映像")
        self.assertLess(position(script, RECORD_NEW), position(script, GATE))
        # 啟動容器的兩個小函式照給的映像啟動，不自己拼名稱
        self.assertIn('"$1" python supervisor.py', function_body(script, "run_relay"))
        self.assertIn('"$1" python manager.py', function_body(script, "run_manager"))
        for function in ("run_relay", "run_manager"):
            self.assertNotIn("${IMAGE}:", function_body(script, function))
        # 新版用記下的編號啟動；退路一律是「更換前線上在跑的那一個」的編號（映像沒變時，它就是這次的映像）
        step = replacing(DEPLOY)
        self.assertEqual(re.findall(r"run_(?:relay|manager) [^\n|&;]*", step), [START_NEW + " ", 'run_manager "${new_image}" ', 'run_relay "${fallback}" ', 'run_manager "${fallback}"'])
        self.assertEqual(re.findall(r"^ *fallback=[^\n]*$", step, re.M), ['  fallback=""'] + ['    fallback="${online_image}"'] * 2)
        self.assertIn('if [ "${fallback}" != "${new_image}" ]; then', step, "訊息依「是不是換回上一版」分兩種")

    def test_the_check_really_detects_an_image_taken_by_name(self):
        def names(deploy: str) -> list[str]:
            return re.findall(r"^[^\n]*:latest[^\n]*$", on_host(deploy), re.M)

        by_name = changed(DEPLOY, '"${new_image}" python -m unittest', '"${IMAGE}:latest" python -m unittest')
        self.assertEqual(len(names(by_name)), 2, "關卡改回用名稱要抓得到")
        glued = changed(DEPLOY, '"$1" python supervisor.py', '"${IMAGE}:$1" python supervisor.py')
        self.assertIn("${IMAGE}:", function_body(on_host(glued), "run_relay"))
        late = changed(DEPLOY, RECORD_NEW + "\n", "").replace('  fallback=""', "  " + RECORD_NEW + '\n  fallback=""', 1)
        with self.assertRaises(AssertionError):
            self.assertLess(position(on_host(late), RECORD_NEW), position(on_host(late), GATE))

    def test_the_check_really_detects_tagging_at_build_time(self):
        stage = without_comments(BUILD_BEFORE_THE_FIX)
        self.assertIn("docker tag", stage)
        self.assertIn(":prev", stage)


class StepOrderTest(unittest.TestCase):
    def test_logs_are_saved_after_the_stop_and_before_the_removal(self):
        self.assertEqual(order_of(function_body(on_host(DEPLOY), "stop_new"), [STOP, SAVE, REMOVE]), [STOP, SAVE, REMOVE])
        save = 'docker logs "${1}" > "${2}.tmp" 2>&1 && [ -s "${2}.tmp" ]'
        self.assertIn(f"if {save}; then", function_body(on_host(DEPLOY), "save_log"))
        # 整份腳本裡，存整份紀錄只走 save_log 這一條路（另外兩處 docker logs --tail 只是把最後幾行印到畫面上）
        self.assertEqual(re.findall(r"docker logs (?!--tail)[^\n;]*", on_host(DEPLOY)), [save])

    def test_the_replaced_and_the_failed_logs_never_share_a_file(self):
        step = replacing(DEPLOY)
        self.assertEqual(re.findall(r"^ *stop_new[^\n]*", step, re.M), ["  stop_new previous", "    stop_new failed"])
        self.assertLess(position(step, "stop_new previous"), position(step, START_NEW))
        self.assertLess(position(step, START_NEW), position(step, "stop_new failed"))

    def test_leftover_status_is_cleared_after_the_old_containers_stop_and_before_the_new_ones_start(self):
        step = replacing(DEPLOY)
        clear = "rm -f manager/state.json bots/*/status.json"
        self.assertLess(position(step, "stop_new previous"), position(step, clear), "太早清，會被還在跑的舊程式寫回來")
        self.assertLess(position(step, clear), position(step, START_NEW))

    def test_the_check_really_detects_a_wrong_order(self):
        stop = 'docker stop -t 60 "${name}" >/dev/null 2>&1 || true'
        save = 'save_log "${name}" "logs/x.previous.log"'
        remove = 'docker rm "${name}" >/dev/null 2>&1 || true'
        self.assertEqual(order_of("\n".join([save, stop, remove]), [STOP, SAVE, REMOVE]), [SAVE, STOP, REMOVE])
        self.assertEqual(order_of("\n".join([stop, remove, save]), [STOP, SAVE, REMOVE]), [STOP, REMOVE, SAVE])
        # 註解裡提到的指令不算數
        self.assertEqual(order_of(without_comments(f"  # {save}\n{stop}  # 之後才 {remove}"), [STOP, SAVE, REMOVE]), [STOP])
        with self.assertRaises(AssertionError):
            position("docker stop", "docker tag")


class FinishesWithoutTheConnectionTest(unittest.TestCase):
    def test_the_whole_fifth_step_lives_inside_one_function(self):
        script = on_host(DEPLOY)
        body = function_body(script, PROTECTED)
        # 開頭那一行出現兩次：一次直接印到連線那一端，一次寫進主機上的過程。兩次都在函式裡、文字相同
        self.assertEqual(script.count('echo "==> 5/5 換上新的容器"'), 2)
        self.assertEqual(body.count('echo "==> 5/5 換上新的容器"'), 2)
        self.assertEqual(script.count("==> 5/5"), 2)
        self.assertLess(position(script, 'echo "==> 4/5'), position(script, f"{PROTECTED}() {{"), "要排在兩道關卡之後")

    def test_outside_a_function_only_the_two_gates_use_docker_and_only_known_functions_are_called(self):
        # 寫在函式外面的指令一讀到就執行：不受保護，腳本沒有完整送到時也照跑。
        # 用「只准這些」而不是「不准那些」：新的 docker 指令、新包一層的小函式都不會漏掉
        script = on_host(DEPLOY)
        found = docker_outside_functions(script)
        self.assertEqual(len(found), 3, found)
        self.assertEqual(found[0], RECORD_NEW[RECORD_NEW.index("docker") :], "第一個只准是「記下這次要換上的映像編號」（只讀）")
        for command in found[1:]:
            self.assertTrue(command.startswith(GATE), f"其餘只准是關卡用的臨時容器：{command}")
        self.assertEqual(called_outside_functions(script), CALLED_OUTSIDE)
        for helper in sorted(CALLED_OUTSIDE - {PROTECTED}):
            self.assertNotIn("docker", function_body(script, helper), f"{helper} 在外面被呼叫，裡面不可以有 docker 指令")

    def test_the_step_probes_the_connection_then_ignores_signals_then_hands_over_its_output(self):
        script = on_host(DEPLOY)
        body = statements(function_body(script, PROTECTED))
        self.assertEqual(body[: len(PROTECTED_HEAD)], PROTECTED_HEAD)
        # 整段的改道與訊號設定就是這五處，後面不可以又改回來
        self.assertEqual(
            redirections_and_traps(script),
            ["exec 9>> logs/deploy.lock", "exec 9>&-", KEEP_CODE.strip(), IGNORE_SIGNALS.strip(), HAND_OVER.strip()],
        )
        # 清掉上一次過程的只有一處：在確認連線還在之後（PROTECTED_HEAD 的順序）
        self.assertEqual(re.findall(r"""^[^\n]*[^>&\n]> ?["']?logs/deploy\.log[^\n]*$""", script, re.M), [PROTECTED_HEAD[3]])

    def test_the_last_line_sent_to_the_host_is_the_bare_call(self):
        script = on_host(DEPLOY)
        self.assertEqual(statements(script)[-1], PROTECTED)
        self.assertEqual(re.findall(rf"^.*\b{PROTECTED}\b.*$", script, re.M), [f"{PROTECTED}() {{", PROTECTED])

    def test_the_lock_is_taken_before_anything_on_the_host_is_changed(self):
        script = on_host(DEPLOY)
        self.assertEqual(statements(outside_functions(script))[: len(HOST_SCRIPT_HEAD)], HOST_SCRIPT_HEAD)
        self.assertLess(position(script, "\nonly_one_at_a_time\n"), position(script, "if [ -d incoming ]; then"), "連暫存區都還沒搬之前")
        lock = function_body(script, "only_one_at_a_time")
        steps = ["exec 9>> logs/deploy.lock", "fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)"]
        self.assertEqual(order_of(lock, steps), steps)
        # 「被別人握著」與「鎖本身出錯」都要停下來，不可以當成沒事
        self.assertEqual(re.findall(r"^  (?:if|elif) [^\n]*$", lock, re.M), ['  if [ "${busy}" -eq 3 ]; then', '  elif [ "${busy}" -ne 0 ]; then'])
        self.assertEqual(lock.count("    exit 1\n"), 2)
        self.assertNotIn("logs/deploy.log", lock.replace("${REMOTE_DIR}/logs/deploy.log", ""), "鎖不可以動到換容器的過程")

    def test_the_output_keeper_writes_the_file_first_never_gives_up_and_holds_no_lock(self):
        script = on_host(DEPLOY)
        keeper = function_body(script, "keep_output")
        self.assertEqual(statements(keeper)[1], "  exec 9>&-", "轉送的這一頭不握鎖：連線卡住時，鎖才不會跟著卡住")
        (snippet,) = python_snippets(keeper)
        self.assertIn("outputs = [1]\n", snippet)
        self.assertIn("outputs.insert(0, os.open(sys.argv[1], os.O_WRONLY | os.O_APPEND | os.O_CREAT", snippet, "檔案排在連線那一端之前")
        self.assertIn("except OSError:\n            outputs.remove(fd)", snippet, "哪一邊送不出去就不再試那一邊")
        for stops in ("sys.exit", "raise", "os._exit"):
            self.assertNotIn(stops, snippet, "它先停下來的話，第 5 步下一次輸出就沒有人接收")
        # 轉送的程式不是讀到結尾才結束時，要有人接手把剩下的讀完；對連線印的那一句放在子程序裡
        steps = ["""' "${1}" || {""", """( echo "${note}" ) 2>/dev/null || true""", """cat >> "${1}" || cat > /dev/null || true"""]
        self.assertEqual(order_of(keeper, steps), steps)
        # 最後一行的結束代碼：第 5 步結束時留下的小檔，和這裡讀的要是同一個
        self.assertIn('"${1%.log}.code"', keeper)
        self.assertEqual("logs/deploy.log"[: -len(".log")] + ".code", "logs/deploy.code")
        self.assertIn("> logs/deploy.code", KEEP_CODE)
        self.assertRegex(keeper, r"""到這裡結束，結束代碼 \$\{code\}[^\n]*>> "\$\{1\}" \|\| true\n""")
        self.assertEqual(script.count("keep_output"), 2, "只有第 5 步改道的那一行用它")

    def test_the_code_handed_to_python_is_plain_ascii(self):
        # 當成參數交給 python 的程式碼，在沒有設定語系的主機上，舊版 python 讀不了裡面的中文；本機演練看不出來。
        # 要看原樣的那一段：寫在裡面的註解也會一起交給 python
        snippets = python_snippets(sent_to_host(DEPLOY))
        self.assertEqual(len(snippets), 2, "keep_output 與 only_one_at_a_time 各一段")
        for snippet in snippets:
            self.assertTrue(snippet.isascii(), snippet)

    def test_this_end_keeps_the_exit_code_of_the_connection(self):
        before = statements(without_comments(DEPLOY[: position(DEPLOY, 'ssh "${HOST}" IMAGE=')]))
        self.assertEqual(before[-1], "set +e", "接住結束代碼之前，不可以讓腳本在連線失敗時直接結束")
        after = after_sending(DEPLOY)
        self.assertEqual(after[0], "code=$?", "中間多任何一個指令，記到的就是那個指令的結束代碼")
        self.assertEqual(after[-1], 'exit "${code}"')
        self.assertIn('if [ "${code}" -eq 255 ]; then', after)

    def test_the_checks_really_detect_an_unprotected_step(self):
        # 修改前的樣子：整段寫在最外層
        self.assertEqual(len(docker_outside_functions(STEP_FIVE_BEFORE_THE_FIX)), 1)
        with self.assertRaises(AssertionError):
            function_body(STEP_FIVE_BEFORE_THE_FIX, PROTECTED)

        def head(deploy: str) -> list[str]:
            return statements(function_body(on_host(deploy), PROTECTED))[: len(PROTECTED_HEAD)]

        ignore, hand_over, keep_code = IGNORE_SIGNALS + "\n", HAND_OVER + "\n", KEEP_CODE + "\n"
        self.assertNotEqual(head(changed(DEPLOY, ignore + hand_over, hand_over + ignore)), PROTECTED_HEAD, "順序反了要抓得到")
        self.assertNotEqual(head(changed(DEPLOY, keep_code, "")), PROTECTED_HEAD, "沒有留下結束代碼要抓得到")
        self.assertNotEqual(head(changed(DEPLOY, hand_over, hand_over.replace(" 2>&1", ""))), PROTECTED_HEAD)
        self.assertNotEqual(head(changed(DEPLOY, PROBE + "\n  #", "  #")), PROTECTED_HEAD, "沒有先確認連線還在要抓得到")
        reset = changed(DEPLOY, hand_over, hand_over + "  docker ps >/dev/null && trap - HUP PIPE\n")
        self.assertIn("trap - HUP PIPE", redirections_and_traps(on_host(reset)), "不在行首的也要抓得到")

        for wrong in (f"{PROTECTED} || true", f"if {PROTECTED}; then :; fi", f"{PROTECTED}\necho 部署完成"):
            with self.subTest(wrong):
                broken = on_host(changed(DEPLOY, f"\n{PROTECTED}\nREMOTE\n", f"\n{wrong}\nREMOTE\n"))
                self.assertNotEqual(statements(broken)[-1], PROTECTED)

        # 函式外面多了名單以外的東西：沒列過的 docker 指令、另外包一層的小函式
        stray = on_host(changed(DEPLOY, 'echo "==> 4/5', 'docker restart "${RELAY_NAME}"\necho "==> 4/5'))
        self.assertEqual(len(docker_outside_functions(stray)), 4)
        wrapped = on_host(changed(DEPLOY, 'echo "==> 4/5', 'tidy() {\n  docker container prune -f\n}\ntidy\necho "==> 4/5'))
        self.assertEqual(called_outside_functions(wrapped), CALLED_OUTSIDE | {"tidy"})

        late = on_host(changed(DEPLOY, "}\nonly_one_at_a_time\n", "}\n").replace("\nfix_owner\n", "\nonly_one_at_a_time\nfix_owner\n", 1))
        self.assertNotEqual(statements(outside_functions(late))[: len(HOST_SCRIPT_HEAD)], HOST_SCRIPT_HEAD, "鎖拿得太晚要抓得到")

        commented = changed(DEPLOY, "outputs = [1]\n", "outputs = [1]  # 連線那一端\n")
        self.assertFalse(python_snippets(sent_to_host(commented))[1].isascii(), "註解裡的中文也要抓得到")
        self.assertNotEqual(after_sending(changed(DEPLOY, "\nREMOTE\ncode=$?\n", "\nREMOTE\necho 完成\ncode=$?\n"))[0], "code=$?")


if __name__ == "__main__":
    unittest.main()
