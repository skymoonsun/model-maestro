'use client';

import { useEffect, useRef, useState } from 'react';
import { apiErrorMessage, liveApi, type LiveEvent } from '@/lib/api';
import { Badge } from '@/components/ui/badge';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table';

const RECENT_LIMIT = 100;

function elapsed(since: number, now: number) {
    const seconds = Math.max(0, Math.round(now - since));
    return seconds < 60 ? `${seconds}s` : `${Math.floor(seconds / 60)}m ${seconds % 60}s`;
}

function statusBadge(code?: number | null) {
    if (code === 499) return <Badge variant="secondary">client left</Badge>;
    if (code && code >= 400) return <Badge variant="destructive">{code}</Badge>;
    return <Badge variant="outline">{code ?? '—'}</Badge>;
}

export default function LivePage() {
    const [inflight, setInflight] = useState<Record<string, LiveEvent>>({});
    const [recent, setRecent] = useState<LiveEvent[]>([]);
    const [state, setState] = useState<'connecting' | 'live' | 'lost'>('connecting');
    const [problem, setProblem] = useState('');
    const [now, setNow] = useState(() => Date.now() / 1000);
    const retry = useRef<ReturnType<typeof setTimeout> | null>(null);

    useEffect(() => {
        const tick = setInterval(() => setNow(Date.now() / 1000), 1000);
        return () => clearInterval(tick);
    }, []);

    useEffect(() => {
        let stop = () => {};
        let closed = false;
        const connect = () => {
            setState('connecting');
            stop = liveApi.follow({
                onSnapshot: (entries) => {
                    setState('live');
                    setProblem('');
                    setInflight(Object.fromEntries(entries.map((entry) => [entry.rid, entry])));
                },
                onEvent: (event) => {
                    if (event.type === 'end') {
                        setInflight((current) => {
                            const next = { ...current };
                            delete next[event.rid];
                            return next;
                        });
                        setRecent((current) => [event, ...current].slice(0, RECENT_LIMIT));
                    } else {
                        setInflight((current) => ({ ...current, [event.rid]: event }));
                    }
                },
                onError: (error) => {
                    if (closed) return;
                    setState('lost');
                    setProblem(apiErrorMessage(error));
                    retry.current = setTimeout(connect, 5000);
                },
            });
        };
        connect();
        return () => {
            closed = true;
            stop();
            if (retry.current) clearTimeout(retry.current);
        };
    }, []);

    const running = Object.values(inflight).sort((a, b) => a.ts - b.ts);

    return (
        <div className="space-y-6">
            <Card>
                <CardHeader>
                    <CardTitle className="flex items-center gap-3">
                        In flight <Badge>{running.length}</Badge>
                        <Badge variant={state === 'live' ? 'outline' : 'secondary'}>{state}</Badge>
                    </CardTitle>
                    <CardDescription>
                        Requests being served right now. Events carry who and which model — never the content of a request.
                        {problem && <span className="block text-destructive">{problem} — retrying…</span>}
                    </CardDescription>
                </CardHeader>
                <CardContent>
                    <Table>
                        <TableHeader>
                            <TableRow>
                                <TableHead>User</TableHead><TableHead>Model</TableHead><TableHead>Group</TableHead>
                                <TableHead>Source</TableHead><TableHead>Endpoint</TableHead><TableHead className="text-right">Running</TableHead>
                            </TableRow>
                        </TableHeader>
                        <TableBody>
                            {running.map((entry) => (
                                <TableRow key={entry.rid}>
                                    <TableCell>{entry.username || '—'}</TableCell>
                                    <TableCell className="font-mono text-xs">{entry.model}</TableCell>
                                    <TableCell className="font-mono text-xs">{entry.group || '—'}</TableCell>
                                    <TableCell>{entry.source || '—'}</TableCell>
                                    <TableCell className="font-mono text-xs">{entry.url_path}</TableCell>
                                    <TableCell className="text-right">{elapsed(entry.ts, now)}</TableCell>
                                </TableRow>
                            ))}
                            {!running.length && (
                                <TableRow><TableCell colSpan={6} className="text-center text-muted-foreground">Nothing in flight</TableCell></TableRow>
                            )}
                        </TableBody>
                    </Table>
                </CardContent>
            </Card>

            <Card>
                <CardHeader>
                    <CardTitle>Just finished</CardTitle>
                    <CardDescription>The last {RECENT_LIMIT} requests that ended while this page was open.</CardDescription>
                </CardHeader>
                <CardContent>
                    <Table>
                        <TableHeader>
                            <TableRow>
                                <TableHead>User</TableHead><TableHead>Model</TableHead><TableHead>Group</TableHead>
                                <TableHead>Status</TableHead><TableHead className="text-right">Duration</TableHead>
                                <TableHead className="text-right">Tokens</TableHead>
                            </TableRow>
                        </TableHeader>
                        <TableBody>
                            {recent.map((entry, index) => (
                                <TableRow key={`${entry.rid}-${index}`}>
                                    <TableCell>{entry.username || '—'}</TableCell>
                                    <TableCell className="font-mono text-xs">{entry.model}</TableCell>
                                    <TableCell className="font-mono text-xs">{entry.group || '—'}</TableCell>
                                    <TableCell>{statusBadge(entry.status_code)}</TableCell>
                                    <TableCell className="text-right">{((entry.duration_ms || 0) / 1000).toFixed(1)}s</TableCell>
                                    <TableCell className="text-right">{(entry.total_tokens || 0).toLocaleString()}</TableCell>
                                </TableRow>
                            ))}
                            {!recent.length && (
                                <TableRow><TableCell colSpan={6} className="text-center text-muted-foreground">Waiting for requests…</TableCell></TableRow>
                            )}
                        </TableBody>
                    </Table>
                </CardContent>
            </Card>
        </div>
    );
}
