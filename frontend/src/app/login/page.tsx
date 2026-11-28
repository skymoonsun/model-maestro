'use client';

import { useState, Suspense } from 'react';
import { useRouter, useSearchParams } from 'next/navigation';
import { Loader2 } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { toast } from 'sonner';
import { setSession } from '@/lib/api';

function LoginForm() {
    const router = useRouter();
    const [redirect, setRedirect] = useState('/');
    
    // We use a separate component for search params to allow pre-rendering
    const SearchParamsFetcher = () => {
        const searchParams = useSearchParams();
        const red = searchParams.get('redirect');
        if (red && redirect !== red) {
            setRedirect(red);
        }
        return null;
    };
    const [username, setUsername] = useState('');
    const [password, setPassword] = useState('');
    const [token, setToken] = useState('');
    const [mode, setMode] = useState<'password' | 'token'>('password');
    const [loading, setLoading] = useState(false);

    const handleSubmit = async (e: React.FormEvent) => {
        e.preventDefault();
        if (mode === 'password' ? !username.trim() || !password : !token.trim()) {
            toast.error(mode === 'password' ? 'Please enter username and password' : 'Please enter a token');
            return;
        }
        setLoading(true);
        try {
            const res = await fetch('/api/auth/login', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(
                    mode === 'password' ? { username: username.trim(), password } : { token: token.trim() }),
            });
            const data = await res.json();

            if (!res.ok) {
                toast.error(data.error || 'Login failed');
                setLoading(false);
                return;
            }

            if (data.token && typeof window !== 'undefined') {
                setSession({ token: data.token, role: data.role === 'user' ? 'user' : 'admin', username: data.username });
            }
            toast.success('Login successful');
            router.push(data.role === 'user' ? '/me' : redirect);
            router.refresh();
        } catch {
            toast.error('Login failed');
        } finally {
            setLoading(false);
        }
    };

    return (
        <div className="min-h-screen flex items-center justify-center bg-background p-4">
            <Card className="w-full max-w-md">
                <CardHeader className="text-center">
                    <div className="flex justify-center mb-4">
                        <img src="/logo.png" alt="Model Maestro" width={200} height={54} className="h-12 w-auto" />
                    </div>
                    <CardTitle className="text-xl">Model Maestro</CardTitle>
                    <CardDescription>
                        {mode === 'password'
                            ? 'Sign in with your username and password'
                            : 'Sign in with your API key, or the admin token'}
                    </CardDescription>
                </CardHeader>
                <CardContent>
                    <form onSubmit={handleSubmit} className="space-y-4">
                        {mode === 'token' && (
                            <div className="space-y-2">
                                <label htmlFor="token" className="text-sm font-medium">
                                    Token
                                </label>
                                <Input
                                    id="token"
                                    type="password"
                                    placeholder="API key or admin token"
                                    value={token}
                                    onChange={(e) => setToken(e.target.value)}
                                    autoComplete="off"
                                    disabled={loading}
                                />
                            </div>
                        )}
                        {mode === 'password' && (<>
                        <div className="space-y-2">
                            <label htmlFor="username" className="text-sm font-medium">
                                Username
                            </label>
                            <Input
                                id="username"
                                type="text"
                                placeholder="admin"
                                value={username}
                                onChange={(e) => setUsername(e.target.value)}
                                autoComplete="username"
                                disabled={loading}
                            />
                        </div>
                        <div className="space-y-2">
                            <label htmlFor="password" className="text-sm font-medium">
                                Password
                            </label>
                            <Input
                                id="password"
                                type="password"
                                placeholder="••••••••"
                                value={password}
                                onChange={(e) => setPassword(e.target.value)}
                                autoComplete="current-password"
                                disabled={loading}
                            />
                        </div>
                        </>)}
                        <Button type="submit" className="w-full" disabled={loading}>
                            {loading ? 'Signing in...' : 'Sign in'}
                        </Button>
                        <button
                            type="button"
                            className="w-full text-sm text-muted-foreground hover:text-foreground"
                            onClick={() => setMode(mode === 'password' ? 'token' : 'password')}
                        >
                            {mode === 'password' ? 'Use a token instead' : 'Use a username and password'}
                        </button>
                    </form>
                    <Suspense fallback={null}>
                        <SearchParamsFetcher />
                    </Suspense>
                </CardContent>
            </Card>
        </div>
    );
}

export default function LoginPage() {
    return (
        <Suspense fallback={<div className="min-h-screen flex items-center justify-center"><Loader2 className="h-6 w-6 animate-spin text-primary" /></div>}>
            <LoginForm />
        </Suspense>
    );
}
