# 编译/测试准入（swift、xcodebuild、go、npm、pnpm、pytest）：agent 会话（Claude Code、aiw 执行方、Codex）把本目录挪到 PATH 最前；主人自己的终端不动。
# agent 会话还通过 GRADLE_OPTS 限制 Gradle 并行与守护进程空闲时长（包括 ./gradlew）；AIW_GRADLE_LIMITS=0 关闭。
# 由 ~/.zshenv 和 ~/.zprofile 各引用一次：登录 shell 的 /etc/zprofile（path_helper）会把系统路径重新排到前面。
if [[ -n "${CLAUDECODE-}${AIW_NESTED-}${CODEX_THREAD_ID-}${CODEX_SANDBOX-}" ]]; then
  # owner 只发现一次，子 shell 继承；只认明确的代理祖先。
  if [[ -z "${AIW_OWNER_PID-}" ]]; then
    if [[ -n "${CLAUDE_PID-}" ]]; then
      export AIW_OWNER_PID="$CLAUDE_PID"
    else
      _aiw_owner_cursor=$$
      for _aiw_owner_depth in {1..8}; do
        _aiw_owner_info=(${(f)"$(/bin/ps -o ppid=,comm= -p "$_aiw_owner_cursor" 2>/dev/null)"})
        [[ -n "$_aiw_owner_info" ]] || break
        _aiw_owner_fields=(${=_aiw_owner_info})
        _aiw_owner_parent=${_aiw_owner_fields[1]-}
        _aiw_owner_comm=${_aiw_owner_fields[-1]-}
        case "${_aiw_owner_comm:t}" in
          codex|claude|pi|omp|opencode) export AIW_OWNER_PID="$_aiw_owner_cursor"; break ;;
        esac
        [[ "$_aiw_owner_parent" == <-> && "$_aiw_owner_parent" -gt 1 ]] || break
        _aiw_owner_cursor=$_aiw_owner_parent
      done
      unset _aiw_owner_cursor _aiw_owner_depth _aiw_owner_info _aiw_owner_fields _aiw_owner_parent _aiw_owner_comm
    fi
  fi
  # AIW_SHIMS 给会自己改 PATH 的脚本用（如 Heya 的 update-local.sh），改完再把它放回最前。
  export AIW_SHIMS="${${(%):-%x}:A:h}"
  path=("$AIW_SHIMS" ${path:#$AIW_SHIMS})
  # 沙箱里（如 Codex）读不到核数，在外面算好传下去。
  [[ -z "${AIW_BUILD_JOBS-}" ]] && (( $(sysctl -n hw.ncpu 2>/dev/null || echo 0) >= 2 )) && export AIW_BUILD_JOBS=$(( $(sysctl -n hw.ncpu) / 2 ))
  # 绕过本目录直接调到 go 的（如 PATH 前面又加了 /opt/homebrew/bin）也限并行；命令行的 -p 优先。
  [[ -n "${AIW_BUILD_JOBS-}" && " ${GOFLAGS-} " != *" -p="* ]] && export GOFLAGS="${GOFLAGS:+$GOFLAGS }-p=$AIW_BUILD_JOBS"
  # ./gradlew 不经 PATH 包装；保留用户已有属性，重复 source 不重复追加。
  if [[ "${AIW_GRADLE_LIMITS-}" != 0 ]]; then
    [[ -n "${AIW_BUILD_JOBS-}" && " ${GRADLE_OPTS-} " != *" -Dorg.gradle.workers.max="* ]] && export GRADLE_OPTS="${GRADLE_OPTS:+$GRADLE_OPTS }-Dorg.gradle.workers.max=$AIW_BUILD_JOBS"
    [[ " ${GRADLE_OPTS-} " != *" -Dorg.gradle.daemon.idletimeout="* ]] && export GRADLE_OPTS="${GRADLE_OPTS:+$GRADLE_OPTS }-Dorg.gradle.daemon.idletimeout=${AIW_GRADLE_IDLE_MS:-600000}"
  fi
  # 整个 agent shell 降到低优先级：tsc、node --test 等不经上面包装的命令也让位给主人的前台 App。
  # 用绝对值（不用 -n 增量），嵌套 shell 不会越降越低；已经更低的 renice 会被拒绝，忽略即可。
  # 标记随环境传给子进程，子 shell 已继承优先级，不再重复 fork。AIW_AGENT_NICE=0 关闭。
  if [[ "${AIW_AGENT_NICE-10}" != 0 && "${AIW_AGENT_NICED-}" != 1 ]]; then
    /usr/bin/renice "${AIW_AGENT_NICE-10}" -p $$ >/dev/null 2>&1
    export AIW_AGENT_NICED=1
  fi
fi
