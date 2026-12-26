import * as os from 'node:os';
import * as vscode from 'vscode';
import {
  LanguageClient,
  LanguageClientOptions,
  ServerOptions,
  TransportKind,
} from 'vscode-languageclient/node';
import {
  SQLCTX_PYTHON_FILE_GLOBS,
  SQLCTX_INSTALL_COMMAND,
  SQLCTX_SQL_FILE_GLOB,
  buildDocumentSelector,
  buildServerCommand,
  getUserServerCommand,
  getStartupFailure,
  resolveBareCommandOnPath,
} from './lspConfig';

let client: LanguageClient | undefined;

function showMissingCliPrompt(): void {
  vscode.window
    ?.showErrorMessage(
      `sqlctx CLI not found. Install with: ${SQLCTX_INSTALL_COMMAND}`,
      'Copy Install Command'
    )
    ?.then((selection) => {
      if (selection === 'Copy Install Command') {
        vscode.env.clipboard.writeText(SQLCTX_INSTALL_COMMAND);
        vscode.window.showInformationMessage('Install command copied to clipboard');
      }
    });
}

async function startClient(context: vscode.ExtensionContext): Promise<void> {
  if (client || !vscode.workspace.isTrusted) {
    return;
  }

  const config = vscode.workspace.getConfiguration('sqlctx');
  if (!config.get<boolean>('lsp.enabled', true)) {
    return;
  }

  const configuredCommand = getUserServerCommand(config.inspect<string>('lsp.path'));
  const resolvedCommand = resolveBareCommandOnPath(configuredCommand);
  if (!resolvedCommand) {
    showMissingCliPrompt();
    return;
  }

  const pythonEnabled = config.get<boolean>('lsp.python.enabled', true);
  const watchers = [vscode.workspace.createFileSystemWatcher(SQLCTX_SQL_FILE_GLOB)];
  if (pythonEnabled) {
    for (const glob of SQLCTX_PYTHON_FILE_GLOBS) {
      watchers.push(vscode.workspace.createFileSystemWatcher(glob));
    }
  }

  const baseCommand = buildServerCommand(resolvedCommand);
  const serverOptions: ServerOptions =
    process.platform === 'win32'
      ? {
          ...baseCommand,
          transport: TransportKind.stdio,
          options: { cwd: os.homedir() },
        }
      : {
          ...baseCommand,
          transport: TransportKind.stdio,
        };

  const clientOptions: LanguageClientOptions = {
    documentSelector: buildDocumentSelector(pythonEnabled),
    synchronize: {
      fileEvents: watchers,
    },
  };

  const nextClient = new LanguageClient(
    'sqlctx',
    'sqlctx Language Server',
    serverOptions,
    clientOptions
  );
  client = nextClient;

  try {
    await nextClient.start();
    for (const watcher of watchers) {
      context.subscriptions.push(watcher);
    }
  } catch (error) {
    if (client === nextClient) {
      client = undefined;
    }
    for (const watcher of watchers) {
      watcher.dispose?.();
    }
    try {
      await nextClient.dispose?.();
    } catch {
      // Ignore cleanup failures after an unsuccessful startup.
    }

    const failure = getStartupFailure(error);
    if (failure.missingCli) {
      showMissingCliPrompt();
    } else {
      vscode.window?.showErrorMessage(`Failed to start sqlctx LSP: ${failure.message}`);
    }
  }
}

export async function activate(context: vscode.ExtensionContext) {
  if (!vscode.workspace.isTrusted) {
    if (typeof vscode.workspace.onDidGrantWorkspaceTrust === 'function') {
      context.subscriptions.push(
        vscode.workspace.onDidGrantWorkspaceTrust(() => {
          void startClient(context);
        })
      );
    }
    return;
  }

  await startClient(context);
}

export function deactivate(): Thenable<void> | undefined {
  const active = client;
  client = undefined;
  if (!active) {
    return undefined;
  }
  return active.stop();
}
