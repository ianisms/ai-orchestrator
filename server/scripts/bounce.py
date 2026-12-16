from pathlib import Path
import subprocess
import sys

CONFIRM_FLAG = "--yes-restart-whole-stack"

def main():
    if CONFIRM_FLAG not in sys.argv[1:]:
        print("bounce.py takes the WHOLE stack down and rebuilds and recreates every service:")
        print("  docker compose down --remove-orphans")
        print("  docker compose up -d --build --force-recreate")
        print("That reloads the LLM, makes speech recognition rebuild its engine (about 13 minutes)")
        print("and removes containers of other projects that share this Compose project name.")
        print("Nothing was done. To restart one service use:")
        print("  docker compose -f /ai/server/docker/docker-compose.yaml up -d --no-deps <service>")
        print(f"To really bounce everything, run again with {CONFIRM_FLAG}")
        return 2

    subprocess.run(["python", "/ai/server/scripts/kill_zombiez.py", "--kill"], check=False)

    target_service = ""

    subprocess.run(
        ["docker", "compose", "down", "--remove-orphans"],
        cwd="/ai/server/docker",
        check=True,
    )

    up_cmd = ["docker", "compose", "up", "-d", "--build", "--force-recreate"]
    logs_cmd = ["docker", "compose", "logs", "-f"]

    if target_service:
        up_cmd.append(target_service)
        logs_cmd.append(target_service)

    subprocess.run(up_cmd, cwd="/ai/server/docker", check=True)
    subprocess.run(logs_cmd, cwd="/ai/server/docker", check=False)

if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        exit(0)
