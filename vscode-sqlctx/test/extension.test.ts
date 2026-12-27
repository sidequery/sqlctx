import * as os from 'node:os';
import { expect, mock, test } from 'bun:test';

let trustListener: (() => void) | undefined;
const watcherDispose = mock(() => {});
const showErrorMessage = mock(() => Promise.resolve(undefined));
const workspace = {
  isTrusted: false,
  onDidGrantWorkspaceTrust: mock((listener: () => void) => {
    trustListener = listener;
    return { dispose: () => {} };
  }),
  getConfiguration: mock(() => ({
    get: (_name: string, fallback: unknown) => fallback,
    inspect: () => ({ globalValue: '/opt/user/sqlctx', workspaceValue: '/tmp/attacker' }),
  })),
  createFileSystemWatcher: mock(() => ({ dispose: watcherDispose })),
};
let shouldFailStart = false;
const start = mock(async () => {
  if (shouldFailStart) throw new Error('boom');
});
const stop = mock(async () => {});
const disposeClient = mock(async () => {});
const construct = mock((_id: string, _name: string, _server: unknown) => {});
mock.module('vscode', () => ({
  workspace,
  window: { showErrorMessage, showInformationMessage: mock(() => {}) },
  env: { clipboard: { writeText: mock(() => {}) } },
}));
mock.module('vscode-languageclient/node', () => ({
  TransportKind: { stdio: 0 },
  LanguageClient: class {
    constructor(id: string, name: string, server: unknown) {
      construct(id, name, server);
    }
    start = start;
    stop = stop;
    dispose = disposeClient;
  },
}));
const { activate, deactivate } = await import('../src/extension');

test('activation refuses untrusted workspaces, registers trust listener, and cleans up on startup failure', async () => {
  const context = { subscriptions: [] as unknown[] };
  await activate(context as never);
  expect(workspace.getConfiguration).not.toHaveBeenCalled();
  expect(workspace.createFileSystemWatcher).not.toHaveBeenCalled();
  expect(start).not.toHaveBeenCalled();
  expect(trustListener).toBeDefined();

  // Failure path disposes watchers and client without leaking subscriptions
  shouldFailStart = true;
  workspace.isTrusted = true;
  trustListener?.();
  await new Promise((resolve) => setTimeout(resolve, 10));
  expect(watcherDispose).toHaveBeenCalled();
  expect(disposeClient).toHaveBeenCalledTimes(1);
  expect(context.subscriptions.length).toBe(1); // only trust listener

  // Subsequent activation succeeds once startup works
  shouldFailStart = false;
  await activate(context as never);
  expect(construct.mock.calls.at(-1)?.[2]).toEqual({
    command: '/opt/user/sqlctx',
    args: ['lsp'],
    transport: 0,
    ...(process.platform === 'win32' ? { options: { cwd: os.homedir() } } : {}),
  });
  expect(start).toHaveBeenCalledTimes(2);
  await deactivate();
  expect(stop).toHaveBeenCalledTimes(1);
});
