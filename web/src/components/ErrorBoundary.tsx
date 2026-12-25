import { Component, type ErrorInfo, type ReactNode } from "react";

interface Props {
  children: ReactNode;
}

interface State {
  hasError: boolean;
  message: string;
}

export class ErrorBoundary extends Component<Props, State> {
  state: State = { hasError: false, message: "" };

  static getDerivedStateFromError(error: Error): State {
    return { hasError: true, message: error?.message || "Unexpected UI error" };
  }

  componentDidCatch(error: Error, info: ErrorInfo) {
    console.error("DJ Site UI error:", error, info);
  }

  render() {
    if (this.state.hasError) {
      return (
        <div className="min-h-screen bg-zinc-950 text-zinc-100 flex items-center justify-center p-6">
          <div className="max-w-sm w-full rounded-2xl border border-zinc-800 bg-zinc-900 p-6 text-center space-y-4">
            <h2 className="text-lg font-bold">Something hiccuped</h2>
            <p className="text-xs text-zinc-400">
              Your party room and music on the server are still running safely. Tap reload to reconnect.
            </p>
            <p className="text-[11px] font-mono text-rose-400 break-words">{this.state.message}</p>
            <button
              onClick={() => window.location.reload()}
              className="w-full rounded-xl bg-violet-600 hover:bg-violet-500 py-2.5 text-sm font-semibold text-white"
            >
              Reload Party App
            </button>
          </div>
        </div>
      );
    }
    return this.props.children;
  }
}
