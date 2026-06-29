import { ILabShell } from '@jupyterlab/application';
import { NotebookPanel } from '@jupyterlab/notebook';
import { FileEditorWidget } from '@jupyterlab/fileeditor';
import { Widget } from '@lumino/widgets';
import { DisposableDelegate, IDisposable } from '@lumino/disposable';

import { FileTracker } from './FileTracker';
import { getWidgetPath } from './ViewWatcher';
import { postWarmup } from '../client';

// Module-level warmup gating. The first time the user actually focuses a
// cell (or editor) we fire one warmup call so Ollama starts paging weights
// onto the GPU before the first real completion. Subsequent focus events
// are no-ops until resetWarmup() is invoked — currently only on
// provider/model config change, where the resident model may have changed.
let _warmupFired = false;
let _hasActiveCell = false;

function maybeFireWarmup(): void {
  if (_warmupFired) return;
  _warmupFired = true;
  postWarmup().catch(reason => {
    // Warmup is a hint, not a precondition. If it fails we leave the flag
    // set so a transient network blip doesn't cause a retry storm — the
    // next completion will pay the cold-load cost inline and recover.
    console.warn('[CellSense] Warmup failed:', reason);
  });
}

export function resetWarmup(): void {
  _warmupFired = false;
}

export function fireWarmupIfActive(): void {
  if (_hasActiveCell) {
    maybeFireWarmup();
  }
}

export class CursorWatcher {
  private _currentDisposables: IDisposable[] = [];

  constructor(labShell: ILabShell, tracker: FileTracker) {
    labShell.currentChanged.connect((_, args) => {
      this._detach();
      if (args.newValue) {
        this._attach(args.newValue, tracker);
      } else {
        _hasActiveCell = false;
      }
    });
  }

  private _detach(): void {
    for (const d of this._currentDisposables) d.dispose();
    this._currentDisposables = [];
    _hasActiveCell = false;
  }

  private _attach(widget: Widget, tracker: FileTracker): void {
    const path = getWidgetPath(widget);
    if (!path) return;

    if (widget instanceof NotebookPanel) {
      this._attachNotebook(widget, path, tracker);
    } else if (widget instanceof FileEditorWidget) {
      this._attachFileEditor(widget, path, tracker);
    }
  }

  private _attachNotebook(panel: NotebookPanel, path: string, tracker: FileTracker): void {
    const onCellChanged = () => {
      this._replaceCellEditorListener(panel, path, tracker);
      if (panel.content.activeCell) {
        _hasActiveCell = true;
        maybeFireWarmup();
      }
    };

    panel.content.activeCellChanged.connect(onCellChanged);
    this._currentDisposables.push(
      new DisposableDelegate(() => panel.content.activeCellChanged.disconnect(onCellChanged))
    );

    this._replaceCellEditorListener(panel, path, tracker);
    if (panel.content.activeCell) {
      _hasActiveCell = true;
      maybeFireWarmup();
    }
  }

  private _cellEditorDisposable: IDisposable | null = null;

  private _replaceCellEditorListener(panel: NotebookPanel, path: string, tracker: FileTracker): void {
    if (this._cellEditorDisposable) {
      this._cellEditorDisposable.dispose();
      this._cellEditorDisposable = null;
    }

    const cell = panel.content.activeCell;
    if (!cell?.editor) return;
    const cellIndex = panel.content.activeCellIndex;
    const editor = cell.editor;

    const onSelection = () => {
      const pos = editor.getCursorPosition();
      tracker.upsert(path, {
        lastCursor: { cellIndex, line: pos.line, column: pos.column }
      });
    };

    editor.model.selections.changed.connect(onSelection);
    this._cellEditorDisposable = new DisposableDelegate(
      () => editor.model.selections.changed.disconnect(onSelection)
    );
    this._currentDisposables.push(this._cellEditorDisposable);
  }

  private _attachFileEditor(widget: FileEditorWidget, path: string, tracker: FileTracker): void {
    const editor = widget.content.editor;
    if (!editor) return;

    const onSelection = () => {
      const pos = editor.getCursorPosition();
      tracker.upsert(path, {
        lastCursor: { line: pos.line, column: pos.column }
      });
    };

    editor.model.selections.changed.connect(onSelection);
    this._currentDisposables.push(
      new DisposableDelegate(() => editor.model.selections.changed.disconnect(onSelection))
    );
    _hasActiveCell = true;
    maybeFireWarmup();
  }
}
