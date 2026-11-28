'use client';

import { useSyncExternalStore } from 'react';
import { usePathname } from 'next/navigation';
import { LogOut } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { toast } from 'sonner';
import { clearAdminToken, getSessionUsername } from '@/lib/api';

const pageTitles: Record<string, string> = {
    '/': 'Dashboard',
    '/users': 'Users',
    '/models/mappings': 'Model Mappings',
    '/models/ollama': 'Ollama Models',
    '/models/groups': 'Model Groups',
    '/models/config': 'Model Config',
    '/system-prompts': 'System Prompts',
    '/nodes': 'Nodes',
    '/tool-sets': 'Tool Sets',
    '/settings': 'Settings',
    '/audit-logs': 'Audit Logs',
    '/guide': 'Integration Guide',
    '/credentials': 'Credentials',
    '/costs': 'Costs',
    '/live': 'Live',
    '/search-providers': 'Web Search',
    '/models/routing': 'Group Routing',
    '/me': 'My Account',
};

const subscribeToNothing = () => () => {};
const noUsername = () => '';

export function Header() {
    const pathname = usePathname();

    const getTitle = () => {
        if (pageTitles[pathname]) return pageTitles[pathname];
        if (pathname.startsWith('/users/')) return 'User Detail';
        if (pathname.startsWith('/nodes/')) return 'Node Detail';
        return 'Admin Panel';
    };

    const handleLogout = async () => {
        const token = typeof window !== 'undefined' ? sessionStorage.getItem('admin_token') : null;
        try {
            // Ends the sign-in session on the gateway too, not only in this browser.
            await fetch('/api/auth/logout', {
                method: 'POST',
                headers: token ? { Authorization: `Bearer ${token}` } : {},
            });
        } catch {
            // signing out locally is still worth doing
        }
        clearAdminToken();
        toast.success('Logged out');
        window.location.replace('/login');
    };
    // sessionStorage is not there on the server: render without the name first, then with it.
    const username = useSyncExternalStore(subscribeToNothing, getSessionUsername, noUsername);

    return (
        <header className="h-16 border-b border-border bg-card/80 backdrop-blur-sm flex items-center justify-between px-6 sticky top-0 z-40">
            <h2 className="text-lg font-semibold">{getTitle()}</h2>
            <Button
                variant="ghost"
                size="sm"
                onClick={handleLogout}
                className="text-muted-foreground hover:text-foreground"
            >
                <LogOut className="h-4 w-4 mr-2" />
                {username ? `Logout (${username})` : 'Logout'}
            </Button>
        </header>
    );
}
