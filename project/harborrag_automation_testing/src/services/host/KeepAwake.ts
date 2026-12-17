import { spawn, type ChildProcess } from 'node:child_process';

/**
 * Keeps the Windows host awake while a long run goes on: no idle sleep, no Modern Standby, display on.
 *
 * Seen live 2026-11-26: Modern Standby froze the Docker VM for about 25 minutes in the middle of a run. The hold is a
 * PowerShell process that calls SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED) and
 * sleeps; the state lasts while that process lives. Returns the function that stops it. Other platforms: no-op.
 */

const ES_CONTINUOUS_SYSTEM_DISPLAY = '0x80000003';

const SCRIPT =
  "Add-Type -MemberDefinition '[DllImport(\"kernel32.dll\")] public static extern uint SetThreadExecutionState(uint esFlags);' " +
  `-Name Keep -Namespace Harbor; [void][Harbor.Keep]::SetThreadExecutionState(${ES_CONTINUOUS_SYSTEM_DISPLAY}); ` +
  'while ($true) { Start-Sleep -Seconds 30 }';

export function keepAwake(): () => void {
  if (process.platform !== 'win32') return () => undefined;

  const child: ChildProcess = spawn('powershell.exe', ['-NoProfile', '-NonInteractive', '-Command', SCRIPT], {
    stdio: 'ignore',
    windowsHide: true
  });
  const stop = () => {
    if (!child.killed) child.kill();
  };
  // A hold outliving the test process would keep the host awake for good: stop it with the process.
  process.once('exit', stop);
  return stop;
}
