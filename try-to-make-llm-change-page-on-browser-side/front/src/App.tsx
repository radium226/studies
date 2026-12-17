import { usePageAgent } from "./agent/usePageAgent.ts";
import { ChatPanel } from "./chat/ChatPanel.tsx";
import { PageEffects } from "./effects/index.tsx";

export function App() {
  const agent = usePageAgent();
  return (
    <>
      <PageEffects state={agent.state} onSliceChange={agent.setSlice} />
      <DemoContent />
      <ChatPanel agent={agent} />
    </>
  );
}

/** Something for the effects to act on: headings, body text, cards. */
function DemoContent() {
  return (
    <main className="mx-auto flex max-w-3xl flex-col gap-10 px-6 py-24 pr-6 lg:pr-[26rem] xl:max-w-5xl">
      <header className="flex flex-col gap-4">
        <p className="font-medium text-(--accent) text-sm uppercase tracking-widest">A study</p>
        <h1 className="font-bold text-5xl leading-tight tracking-tight">A page that listens</h1>
        <p className="max-w-prose text-lg opacity-80">
          The chat at the bottom right talks to an agent on the server. Its tools don't return text to read: they change
          this page, through a typed state the server streams to your browser.
        </p>
      </header>
      <section className="grid gap-4 sm:grid-cols-3">
        {[
          ["Typed", "Every change is a Pydantic model on the server, and a zod schema here."],
          ["Streamed", "Each tool call sends a state snapshot over AG-UI, as it happens."],
          ["Kept", "The page state lives in your browser and comes back on reload."],
        ].map(([title, text]) => (
          <article
            key={title}
            className="rounded-2xl border border-black/10 bg-white/60 p-5 backdrop-blur dark:border-white/10 dark:bg-slate-900/60"
          >
            <h2 className="mb-2 font-semibold">{title}</h2>
            <p className="text-sm opacity-80">{text}</p>
          </article>
        ))}
      </section>
      <blockquote className="border-(--accent) border-l-4 pl-4 italic opacity-80">
        “Make it look like a rainy afternoon in Paris.”
      </blockquote>
    </main>
  );
}
