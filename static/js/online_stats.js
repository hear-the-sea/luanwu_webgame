/**
 * Real-time online user statistics via WebSocket
 */

(function() {
    'use strict';

    // 检查是否支持 WebSocket
    if (!window.WebSocket) {
        console.error('WebSocket is not supported by this browser');
        return;
    }

    // 构建 WebSocket URL
    const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const wsUrl = `${protocol}//${window.location.host}/ws/online-stats/`;

    const STABLE_CONNECTION_DELAY = 30000;
    const reconnectPolicy = window.WebSocketReconnectPolicy.createReconnectPolicy();

    let disconnected = false;
    let lastOnlineCount = null;
    let lastTotalCount = null;

    function updateOnlineStats(data) {
        const onlineCountElement = document.getElementById('online-user-count');
        const totalCountElement = document.getElementById('total-user-count');

        if (onlineCountElement && data.online_count !== undefined) {
            const onlineCount = String(data.online_count);
            if (lastOnlineCount !== onlineCount || String(onlineCountElement.textContent) !== onlineCount) {
                onlineCountElement.textContent = data.online_count;
                lastOnlineCount = onlineCount;
            }
        }

        if (totalCountElement && data.total_count !== undefined) {
            const totalCount = String(data.total_count);
            if (lastTotalCount !== totalCount || String(totalCountElement.textContent) !== totalCount) {
                totalCountElement.textContent = data.total_count;
                lastTotalCount = totalCount;
            }
        }
    }

    const connection = window.WebSocketReconnectPolicy.createManagedWebSocket({
        wsUrl,
        WebSocketCtor: window.WebSocket,
        setTimeoutFn: setTimeout,
        clearTimeoutFn: clearTimeout,
        reconnectPolicy,
        stableDelayMs: STABLE_CONNECTION_DELAY,
        onCreateError(error) {
            console.error('创建 WebSocket 连接失败:', error);
        },
        onOpen() {
            console.log('在线统计 WebSocket 已连接');
        },
        onStable() {
            disconnected = false;
        },
        onMessage(event) {
            try {
                const data = JSON.parse(event.data);
                if (!data || typeof data !== 'object') return;
                updateOnlineStats(data);
                disconnected = false;
            } catch (error) {
                console.error('解析在线统计数据失败:', error);
            }
        },
        onError(error) {
            if (!disconnected) {
                console.error('WebSocket 错误:', error);
                disconnected = true;
            }
        },
        onClose() {
            if (!disconnected) {
                console.log('在线统计 WebSocket 已断开');
                disconnected = true;
            }
        },
        onResume() {
            disconnected = false;
        },
    });

    // 页面加载完成后连接 WebSocket
    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', connection.connect);
    } else {
        connection.connect();
    }

    document.addEventListener('visibilitychange', () => {
        if (document.visibilityState === 'visible' && typeof connection.wake === 'function') {
            connection.wake();
        }
    });
    window.addEventListener('online', () => {
        if (typeof connection.wake === 'function') {
            connection.wake();
        }
    });
    window.addEventListener('pagehide', connection.suspend);
    window.addEventListener('pageshow', connection.resume);
})();
