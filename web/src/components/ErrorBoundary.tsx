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
    console.error("Multi-Jam UI error:", error, info);
  }

  render() {
    if (this.state.hasError) {
      return (
        <div className="min-h-screen bg-[#060608] text-[#f5f5f7] flex items-center justify-center p-6">
          <div className="max-w-sm w-full rounded-2xl border border-white/12 bg-[#111115] p-6 text-center space-y-4">
            <h2 className="text-lg font-bold">Something hiccuped</h2>
            <p className="text-xs text-[#92929e]">
              Your party room and music on the server are still running safely. Tap reload to reconnect.
            </p>
            <p className="text-[11px] font-mono text-rose-400 break-words">{this.state.message}</p>
            <button
              onClick={() => window.location.reload()}
              className="w-full rounded-xl bg-white hover:bg-zinc-200 py-2.5 text-sm font-bold text-[#070709] transition"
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
