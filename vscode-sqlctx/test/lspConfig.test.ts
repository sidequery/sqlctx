import * as os from 'node:os';
import { describe, expect, test } from 'bun:test';
import {
  SQLCTX_PYTHON_FILE_GLOBS,
  SQLCTX_INSTALL_COMMAND,
  SQLCTX_SQL_FILE_GLOB,
  SQLCTX_SQL_LANGUAGE_ID,
  buildDocumentSelector,
  buildServerCommand,
  getStartupFailure,
  getUserServerCommand,
  resolveBareCommandOnPath,
} from '../src/lspConfig';

describe('lspConfig', () => {
  test('only user configuration (globalRemoteValue or globalValue) can select a server executable', () => {
    const settings = { workspaceValue: './malicious', workspaceFolderValue: '/tmp/evil', globalValue: '/opt/my cli' };
    expect(getUserServerCommand(settings)).toBe('/opt/my cli');
    expect(getUserServerCommand({ ...settings, globalRemoteValue: '/remote/bin/sqlctx' })).toBe('/remote/bin/sqlctx');
    expect(getUserServerCommand({ ...settings, globalValue: undefined })).toBe('sqlctx');
    expect(getUserServerCommand(undefined)).toBe('sqlctx');
  });

  test('resolveBareCommandOnPath ignores relative and empty PATH entries on POSIX and Windows', () => {
    const existing = new Set(['/usr/local/bin/sqlctx', './sqlctx', 'C:\\Tools\\sqlctx.EXE']);
    expect(
      resolveBareCommandOnPath('sqlctx', {
        platform: 'linux',
        env: { PATH: ':.:relative/bin:/usr/local/bin' },
        isExecutableFile: (p) => existing.has(p),
      }),
    ).toBe('/usr/local/bin/sqlctx');

    expect(
      resolveBareCommandOnPath('sqlctx', {
        platform: 'win32',
        env: { PATH: ';.;relative;C:\\Tools', PATHEXT: '.EXE;.CMD' },
        isExecutableFile: (p) => existing.has(p),
      }),
    ).toBe('C:\\Tools\\sqlctx.EXE');

    expect(
      resolveBareCommandOnPath('sqlctx', {
        platform: 'win32',
        env: { PATH: '.;relative', PATHEXT: '.EXE' },
        isExecutableFile: () => true,
      }),
    ).toBeNull();
  });

  test('buildServerCommand uses sqlctx lsp args', () => {
    expect(buildServerCommand('sqlctx', 'linux')).toEqual({
      command: 'sqlctx',
      args: ['lsp'],
    });
  });

  test('buildServerCommand starts Windows servers in the user home directory', () => {
    expect(buildServerCommand('sqlctx.exe', 'win32')).toEqual({
      command: 'sqlctx.exe',
      args: ['lsp'],
      options: { cwd: os.homedir() },
    });
  });

  test('marks ENOENT startup errors as missing CLI', () => {
    const failure = getStartupFailure(new Error('spawn sqlctx ENOENT'));
    expect(failure.missingCli).toBe(true);
    expect(failure.message).toContain('ENOENT');
  });

  test('marks not found startup errors as missing CLI', () => {
    const failure = getStartupFailure(new Error('command not found: sqlctx'));
    expect(failure.missingCli).toBe(true);
  });

  test('keeps unknown startup errors as non-cli failures', () => {
    const failure = getStartupFailure(new Error('connection refused'));
    expect(failure.missingCli).toBe(false);
    expect(failure.message).toBe('connection refused');
  });

  test('handles non-Error startup failures safely', () => {
    const failure = getStartupFailure({ message: 'bad object' });
    expect(failure.missingCli).toBe(false);
    expect(failure.message).toBe('Unknown error');
  });

  test('exports stable extension constants', () => {
    expect(SQLCTX_SQL_FILE_GLOB).toBe('**/*.sqlctx.sql');
    expect(SQLCTX_SQL_LANGUAGE_ID).toBe('sqlctx-sql');
    expect(SQLCTX_PYTHON_FILE_GLOBS).toEqual(['**/*.sqlctx.py', '**/sqlctx.py']);
    expect(SQLCTX_INSTALL_COMMAND).toBe('uv pip install "sqlctx[lsp]==0.14.0"');
  });

  test('buildDocumentSelector includes python selectors when enabled', () => {
    expect(buildDocumentSelector(true)).toEqual([
      { scheme: 'file', language: 'sqlctx-sql' },
      { scheme: 'file', language: 'python', pattern: '**/*.sqlctx.py' },
      { scheme: 'file', language: 'python', pattern: '**/sqlctx.py' },
    ]);
  });

  test('buildDocumentSelector only includes sql selector when python is disabled', () => {
    expect(buildDocumentSelector(false)).toEqual([{ scheme: 'file', language: 'sqlctx-sql' }]);
  });
});
