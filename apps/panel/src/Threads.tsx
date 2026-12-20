import { api, type Thread } from "./api";
import { Said } from "./Chat";
import { usePoll } from "./poll";
import { Linked } from "./linked";
import { Back, go, Link, useShown } from "./route";
import { fromNow } from "./time";

/** The conversation's threads, one per topic, newest first. */
export function Threads() {
  const threads = usePoll(api.threads);
  const { shown, list, blank } = useShown(threads);

  return (
    <>
      {list && (
        <section className="task-list thread-list">
          <h2>Threads</h2>
          {threads?.length === 0 && <p className="quiet">None yet. Each topic you raise with Archangel becomes one.</p>}
          <ul>
            {threads?.map((thread) => (
              <li key={thread.id} className={thread.id === shown?.id ? "selected" : ""} onClick={() => go(`/threads/${thread.id}`)}>
                <div>
                  <span className="id">#{thread.id}</span> <State thread={thread} />
                  <time>{fromNow(thread.updated)}</time>
                </div>
                <div className="goal">{thread.title}</div>
                <Size thread={thread} />
              </li>
            ))}
          </ul>
        </section>
      )}
      {shown && <ThreadPage thread={shown} />}
      {blank && <section className="detail thread" />}
    </>
  );
}

function State({ thread }: { thread: Thread }) {
  return <span className={`status ${thread.open ? "open" : "closed"}`}>{thread.open ? "open" : "closed"}</span>;
}

/** How full its context is: a thin bar, acid until it's nearly full; at full it carries on in a new thread. */
function Size({ thread, labelled }: { thread: Thread; labelled?: boolean }) {
  const share = Math.min(1, thread.size / thread.full);
  return (
    <div className={share > 0.8 ? "size nearly-full" : "size"} title={`${thousands(thread.size)} of ${thousands(thread.full)} tokens`}>
      <span style={{ width: `${share * 100}%` }} />
      {labelled && (
        <em>
          {thousands(thread.size)} of {thousands(thread.full)} tokens
        </em>
      )}
    </div>
  );
}

function ThreadPage({ thread }: { thread: Thread }) {
  const detail = usePoll(api.thread, thread.id); // on its own: what was said in it grows while it's open

  return (
    <section className="detail thread">
      <div className="head">
        <Back to="/threads">Threads</Back>
        <h2>
          #{thread.id} {thread.title}
        </h2>
        <p>
          <State thread={thread} />
          <span className="quiet">
            started {fromNow(thread.created)} · last said {fromNow(thread.updated)}
          </span>
        </p>
        <Size thread={thread} labelled />
        {thread.continues && (
          <p className="quiet">
            Carries on from <Link to={`/threads/${thread.continues}`}>#{thread.continues}</Link>, which was full.
          </p>
        )}
        {thread.summary ? (
          <p className="report">
            <Linked text={thread.summary} />
          </p>
        ) : (
          <p className="quiet">Summarised once it's finished: you wrap it up, or it's quiet for a few hours.</p>
        )}
        {!!detail?.tasks.length && (
          <p>
            Tasks:{" "}
            {detail.tasks.map((task) => (
              <Link key={task.id} to={`/tasks/${task.id}`} className="task-link">
                #{task.id} {task.goal}
              </Link>
            ))}
          </p>
        )}
      </div>
      <div className="lines said">
        {detail?.lines.map((line) => <Said key={line.id} line={line} />)}
        {detail && !detail.lines.length && <p className="quiet">Nothing said in it yet.</p>}
      </div>
    </section>
  );
}

const thousands = (tokens: number) => (tokens < 1000 ? `${tokens}` : `${(tokens / 1000).toFixed(1)}k`);
