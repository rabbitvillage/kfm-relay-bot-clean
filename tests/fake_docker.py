"""假的 docker 指令：只用來在本機演練部署腳本送到主機執行的那一段（tests/test_deploy.py）。

它不會啟動任何容器，只把「主機上有哪些映像與容器、各自的狀態」記在一個 JSON 檔裡（位置由環境變數 FAKE_DOCKER_STATE 指定），
並依照部署腳本實際會下的指令去更新、回答：

    images      映像的名稱 → 映像編號（:latest、:prev 現在各指向哪一個）
    store       主機上存在的映像編號。沒有名稱、也沒有容器在用的，會被 image prune 清掉
    image_apps  （可以不給）映像編號 → 建置時加上的 app 標籤。image prune --filter label=app=… 只清標籤相符的；
                沒有記錄的映像照舊當作相符。用來演練「部署另一套時，不可以清掉第一套的映像」
    containers  每個容器啟動時用的名稱或編號（image）、它實際用的映像編號（image_id；名稱之後改指別的也不會變）、
                目前的狀態，以及它到目前為止印出的紀錄（output，停止時會多一行）

部署腳本啟動容器時一律給映像編號（新版、換回的上一版都是）。下面的情境（會不會上線、會不會反覆重啟）講的都是
「這次要換上的版本」，所以用「映像編號和這次映像內測試測的那一個相同」來認（記在 gated）。

測試可以在那個檔案的 scenario 裡指定情境：

    tests_fail      映像內測試失敗
    ready           新的客服機器人容器裡，哪些代號會順利上線
    manager_ready   管理機器人會不會連上 Telegram
    relay_crashes   新的客服機器人容器一啟動就反覆重啟
    run_fails       用這些映像（編號）建立客服機器人的容器時，docker run 本身就失敗
    manager_run_fails   同上，但失敗的是管理機器人的容器
    failed_run_leaves_container   docker run 失敗時留下一個建立好、卻沒有啟動的容器（真的 docker 在啟動那一步失敗時就是這樣）
    tag_fails       docker tag 會失敗
    stop_fails      這些名稱的容器停不下來：docker stop 失敗，容器照樣在跑
    warns           建立容器成功，但 docker 另外印出一行警告（真的 docker 會這樣，印在錯誤輸出那一邊）
    prune_fails     docker image prune 會失敗
    pause_at        腳本跑到以這段文字開頭的 docker 指令時先停下來（只停一次）：通知測試「跑到這裡了」，等它放行才繼續。
                    測試趁這時候讓接收腳本輸出的那一端結束，演練「連線在途中斷了」。
                    通知與放行各走一條管線，編號由環境變數 FAKE_DOCKER_MEETING 給（「通知用,放行用」）

唯一真的會執行的是 supervisor.py --plan：它不連網、不啟動任何東西，直接讀演練用的資料夾，所以拿真的來跑。
"""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATE = Path(os.environ["FAKE_DOCKER_STATE"])


def load() -> dict:
    return json.loads(STATE.read_text(encoding="utf-8"))


def save(state: dict) -> None:
    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")


def take(args: list[str], option: str) -> list[str]:
    """把某個「選項 值」從參數裡全部拿出來，回傳拿到的值。"""
    values = []
    while option in args:
        i = args.index(option)
        values.append(args[i + 1])
        del args[i : i + 2]
    return values


def resolve(state: dict, ref: str) -> str | None:
    """映像的名稱或編號 → 映像編號；主機上沒有就回傳 None。"""
    if ref in state["images"]:
        return state["images"][ref]
    return ref if ref in state["store"] else None


def render(fmt: str, name: str, container: dict) -> str:
    status = "Up 3 seconds" if container["running"] else "Exited (0) 3 seconds ago"
    text = fmt.replace("{{.Names}}", name).replace("{{.Status}}", status)
    text = text.replace("{{.State.Running}}", "true" if container["running"] else "false")
    text = text.replace("{{.RestartCount}}", str(container.get("restart_count", 0)))
    text = text.replace("{{.Image}}", container.get("image_id", ""))  # 容器實際在用的映像編號，不是啟動時用的名稱
    for pattern in (r'\{\{\.Label "(\w+)"\}\}', r'\{\{index \.Config\.Labels "(\w+)"\}\}'):
        text = re.sub(pattern, lambda m: container["labels"].get(m.group(1), ""), text)
    return text


def main(args: list[str]) -> int:
    state = load()
    containers, scenario = state["containers"], state.get("scenario", {})
    state.setdefault("store", [])
    state["store"] += [image_id for image_id in state["images"].values() if image_id not in state["store"]]
    state.setdefault("log", []).append(" ".join(args))
    command, rest = args[0], args[1:]
    code = 0

    if scenario.get("pause_at") and " ".join(args).startswith(scenario["pause_at"]):
        del scenario["pause_at"]
        save(state)  # 停著的期間別的程序可能動到這個檔案（測試會趁這時候再部署一次），所以先存起來，放行之後重讀
        reached, go_on = (int(fd) for fd in os.environ["FAKE_DOCKER_MEETING"].split(","))
        os.write(reached, b"1")
        os.read(go_on, 1)  # 測試放行（或測試那一頭關掉了）才往下做
        state = load()
        containers, scenario = state["containers"], state.get("scenario", {})

    if command == "image" and rest[0] == "inspect":
        rest = list(rest[1:])
        fmt = (take(rest, "-f") or take(rest, "--format") or [""])[0]
        image_id = resolve(state, rest[0])
        if image_id is None:
            print(f"Error response from daemon: No such image: {rest[0]}", file=sys.stderr)
            code = 1
        elif fmt:
            print(fmt.replace("{{.Id}}", image_id))
    elif command == "image" and rest[0] == "prune":
        if scenario.get("prune_fails"):
            print("Error response from daemon: a prune operation is already running", file=sys.stderr)
            code = 1
        else:
            # 沒有名稱、也沒有容器在用的映像才會被清掉（真的 docker 也是這樣）；有指定標籤的話，只清標籤相符的
            wanted = [f.split("=", 2)[2] for f in take(list(rest[1:]), "--filter") if f.startswith("label=app=")]
            apps = state.get("image_apps", {})
            used = set(state["images"].values()) | {container.get("image_id") for container in containers.values()}
            state["store"] = [
                image_id for image_id in state["store"]
                if image_id in used or (wanted and apps.get(image_id, wanted[0]) != wanted[0])
            ]
    elif command == "tag":
        image_id = resolve(state, rest[0])
        if image_id is None or scenario.get("tag_fails"):
            print(f"Error response from daemon: No such image: {rest[0]}", file=sys.stderr)
            code = 1
        else:
            state["images"][rest[1]] = image_id
    elif command == "run":
        rest = list(rest)
        detached = "-d" in rest
        names = take(rest, "--name")
        labels = dict(label.split("=", 1) for label in take(rest, "--label"))
        mounts = take(rest, "-v")
        restart = take(rest, "--restart")
        for option in ("--stop-timeout", "--tmpfs", "--cap-drop", "--security-opt", "--memory", "--pids-limit", "--network"):
            take(rest, option)
        while "--log-opt" in rest:
            take(rest, "--log-opt")
        rest = [a for a in rest if a not in ("-d", "--rm", "--read-only")]
        image, program = rest[0], rest[1:]
        image_id = resolve(state, image)
        if image_id is None:
            print(f"Unable to find image '{image}' locally", file=sys.stderr)
            code = 125
        elif detached:
            name = names[0]
            if name in containers:
                print(f'Conflict. The container name "/{name}" is already in use', file=sys.stderr)
                code = 125
            elif image_id in scenario.get("run_fails" if labels.get("role") == "relay" else "manager_run_fails", []):
                if scenario.get("failed_run_leaves_container"):
                    # 建立好了、啟動失敗：容器留著（沒在跑、沒有任何紀錄），名稱也被它佔住
                    containers[name] = {
                        "image": image, "image_id": image_id, "labels": labels, "mounts": mounts, "program": program,
                        "restart": restart[0] if restart else "no", "running": False, "restart_count": 0, "output": [],
                    }
                print("docker: Error response from daemon: failed to create task for container.", file=sys.stderr)
                code = 125
            else:
                if scenario.get("warns"):
                    print("WARNING: Your kernel does not support swap limit capabilities.", file=sys.stderr)
                crashes = scenario.get("relay_crashes") and labels.get("role") == "relay" and image_id == state.get("gated")
                containers[name] = {
                    "image": image, "image_id": image_id, "labels": labels, "mounts": mounts, "program": program,
                    "restart": restart[0] if restart else "no",
                    "running": not crashes, "restart_count": 3 if crashes else 0,
                    "output": [f"（{name} 的紀錄：用映像 {image_id} 啟動）"],
                }
        elif program[-2:] == ["supervisor.py", "--plan"]:
            base = Path([m for m in mounts if m.endswith(":/app/bots:ro")][0].split(":")[0]).parent
            env = dict(os.environ, BOTS_DIR=str(base / "bots"), MANAGER_DIR=str(base / "manager"), SHARED_ENV=str(base / "shared.env"))
            done = subprocess.run([sys.executable, str(ROOT / "supervisor.py"), "--plan"], env=env, cwd=ROOT, capture_output=True, text=True)
            print(done.stdout, end="")
            code = done.returncode
        elif "unittest" in program:
            state["gated"] = image_id  # 這次要換上的版本
            print("Ran 1 test in 0.001s\n\nFAILED (failures=1)" if scenario.get("tests_fail") else "Ran 1 test in 0.001s\n\nOK")
            code = 1 if scenario.get("tests_fail") else 0
    elif command == "ps":
        rest = list(rest)
        filters = [f.split("=", 1)[1] for f in take(rest, "--filter")]  # label=app=x → app=x；label=slot → slot
        fmt = take(rest, "--format")[0]
        for name, container in containers.items():
            wanted = True
            for item in filters:
                key, _, value = item.partition("=")
                wanted = wanted and key in container["labels"] and (not value or container["labels"][key] == value)
            if wanted:
                print(render(fmt, name, container))
    elif command == "inspect":
        fmt, name = rest[1], rest[2]
        if name not in containers:
            print(f"Error: No such object: {name}", file=sys.stderr)
            code = 1
        else:
            print(render(fmt, name, containers[name]))
    elif command in ("stop", "rm", "start", "rename", "update", "logs", "exec"):
        rest = [a for a in rest if not a.startswith("--tail")]
        if command == "stop":
            rest = rest[2:]  # -t 60
        if command == "update":
            policy, rest = rest[0].split("=", 1)[1], rest[1:]
        if command == "logs" and rest and rest[0].isdigit():
            rest = rest[1:]
        name = rest[0]
        if name not in containers:
            print(f"Error response from daemon: No such container: {name}", file=sys.stderr)
            code = 1
        elif command == "stop" and name in scenario.get("stop_fails", []):
            print(f"Error response from daemon: cannot stop container: {name}", file=sys.stderr)
            code = 1
        elif command == "stop":
            if containers[name]["running"]:
                containers[name].setdefault("output", []).append(f"（{name} 收到停止要求，已正常結束）")
            containers[name]["running"] = False
        elif command == "rm":
            if containers[name]["running"]:
                print("Error: cannot remove a running container", file=sys.stderr)
                code = 1
            else:
                del containers[name]
        elif command == "start":
            containers[name]["running"] = True
        elif command == "rename":
            containers[rest[1]] = containers.pop(name)
        elif command == "update":
            containers[name]["restart"] = policy
        elif command == "logs":
            # 已經停止、還沒移除的容器，紀錄仍然讀得到；從來沒有啟動過的容器什麼都不印（真的 docker 也是這樣）
            if containers[name].get("output"):
                print("\n".join(containers[name]["output"]))
        elif not containers[name]["running"]:
            print(f"Error: container {name} is not running", file=sys.stderr)
            code = 1
        elif rest[1:3] == ["python", "manager.py"]:
            ready = scenario.get("manager_ready", True) and containers[name]["image_id"] == state.get("gated")
            print("管理機器人 @manager_bot 已就緒（業主 1 位）。" if ready else "管理機器人還沒連上 Telegram。")
            code = 0 if ready else 1
        elif "--running" in rest:
            print("\n".join(scenario.get("ready", [])))
        elif "--status" in rest:
            required = rest[rest.index("--require") + 1 :] if "--require" in rest else []
            ready = scenario.get("ready", []) if containers[name]["image_id"] == state.get("gated") else []
            for slot in sorted(set(required) | set(ready)):
                print(f"{slot}　{'運行中' if slot in ready else '啟動中'}")
            code = 0 if set(required) <= set(ready) else 1
    else:
        print(f"假的 docker 不認得這個指令：{' '.join(args)}", file=sys.stderr)
        code = 2

    save(state)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
