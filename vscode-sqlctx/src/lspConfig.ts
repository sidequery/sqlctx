import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';

export const SQLCTX_SQL_FILE_GLOB = '**/*.sqlctx.sql';
export const SQLCTX_SQL_LANGUAGE_ID = 'sqlctx-sql';
export const SQLCTX_PYTHON_FILE_GLOBS = ['**/*.sqlctx.py', '**/sqlctx.py'] as const;
export const PYTHON_LANGUAGE_ID = 'python';
export const SQLCTX_INSTALL_COMMAND = 'uv pip install "sqlctx[lsp]==0.14.0"';

export type ServerCommand = {
  command: string;
  args: string[];
  options?: { cwd: string };
};

export type StartupFailure = {
  message: string;
  missingCli: boolean;
};

export type DocumentSelectorEntry = {
  scheme: 'file';
  language: string;
  pattern?: string;
};

export type UserServerCommandSetting = {
  globalValue?: string;
  globalRemoteValue?: string;
};

export function buildServerCommand(command: string, platform: NodeJS.Platform = process.platform): ServerCommand {
  return {
    command,
    args: ['lsp'],
    ...(platform === 'win32' ? { options: { cwd: os.homedir() } } : {}),
  };
}

export function getUserServerCommand(setting: UserServerCommandSetting | undefined): string {
  // Workspace settings are project input and must never select an executable.
  // Remote user settings take precedence over local user settings when connected to a remote host.
  const remote = setting?.globalRemoteValue?.trim();
  if (remote) return remote;
  const global = setting?.globalValue?.trim();
  if (global) return global;
  return 'sqlctx';
}

function isBareCommandName(command: string): boolean {
  return !command.includes('/') && !command.includes('\\') && !path.isAbsolute(command);
}

/**
 * Resolve a bare command name (such as `'sqlctx'`) strictly against absolute entries in PATH so
 * Windows CreateProcess never resolves a malicious binary from the workspace CWD and POSIX never
 * resolves relative/empty PATH entries. Returns `null` when not found on sanitized PATH.
 */
export function resolveBareCommandOnPath(
  command: string,
  opts: {
    env?: NodeJS.ProcessEnv;
    platform?: NodeJS.Platform;
    isExecutableFile?: (candidate: string) => boolean;
  } = {},
): string | null {
  if (!isBareCommandName(command)) return command;
  const env = opts.env ?? process.env;
  const platform = opts.platform ?? process.platform;
  const pathLib = platform === 'win32' ? path.win32 : path.posix;
  const delimiter = platform === 'win32' ? ';' : ':';
  const rawPath = env.PATH ?? env.Path ?? '';
  const pathEntries = rawPath.split(delimiter).filter((entry) => entry.length > 0 && pathLib.isAbsolute(entry));
  const isExecutableFile =
    opts.isExecutableFile ??
    ((candidate: string) => {
      try {
        const stat = fs.statSync(candidate);
        if (!stat.isFile()) return false;
        if (platform !== 'win32') {
          fs.accessSync(candidate, fs.constants.X_OK);
        }
        return true;
      } catch {
        return false;
      }
    });

  const extensions =
    platform === 'win32'
      ? (env.PATHEXT ?? '.EXE;.CMD;.BAT;.COM')
          .split(';')
          .map((ext) => ext.trim())
          .filter(Boolean)
      : [''];
  const hasExplicitExt = platform === 'win32' && pathLib.extname(command).length > 0;
  const candidateNames =
    platform === 'win32' && !hasExplicitExt
      ? extensions.map((ext) => `${command}${ext}`)
      : [command];

  for (const dir of pathEntries) {
    for (const name of candidateNames) {
      const fullPath = pathLib.join(dir, name);
      if (isExecutableFile(fullPath)) return fullPath;
    }
  }
  return null;
}

export function buildDocumentSelector(enablePython: boolean): DocumentSelectorEntry[] {
  const selectors: DocumentSelectorEntry[] = [
    {
      scheme: 'file',
      language: SQLCTX_SQL_LANGUAGE_ID,
    },
  ];

  if (!enablePython) {
    return selectors;
  }

  for (const pattern of SQLCTX_PYTHON_FILE_GLOBS) {
    selectors.push({
      scheme: 'file',
      language: PYTHON_LANGUAGE_ID,
      pattern,
    });
  }

  return selectors;
}

export function getStartupFailure(error: unknown): StartupFailure {
  const message = error instanceof Error ? error.message : 'Unknown error';
  const normalized = message.toLowerCase();

  return {
    message,
    missingCli: normalized.includes('enoent') || normalized.includes('not found'),
  };
}
