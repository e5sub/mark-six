/* 主题自动切换：默认跟随操作系统外观（prefers-color-scheme） */
(function () {
    'use strict';

    var root = document.documentElement;
    var mediaQuery = window.matchMedia ? window.matchMedia('(prefers-color-scheme: dark)') : null;

    function syncHighlightLinks(theme) {
        var links = document.querySelectorAll('link[data-theme-highlight]');
        for (var i = 0; i < links.length; i++) {
            links[i].disabled = links[i].getAttribute('data-theme-highlight') !== theme;
        }
    }

    function applyTheme() {
        var theme = mediaQuery && mediaQuery.matches ? 'dark' : 'light';
        root.setAttribute('data-theme', theme);
        root.setAttribute('data-bs-theme', theme);
        syncHighlightLinks(theme);
        try {
            window.dispatchEvent(new CustomEvent('mark-six:themechange', {
                detail: { theme: theme }
            }));
        } catch (err) {
            /* 老浏览器没有 CustomEvent 构造器时忽略 */
        }
    }

    /* 清理早期手动切换留下的本地主题偏好，避免与新机制混淆 */
    try {
        window.localStorage.removeItem('mark-six-theme');
        window.localStorage.removeItem('mark-six-theme-signal');
    } catch (err) {
        /* 隐私模式下 localStorage 可能不可用，忽略即可 */
    }

    /* 在样式与正文渲染前同步应用，避免页面闪一下 */
    applyTheme();

    if (mediaQuery) {
        if (typeof mediaQuery.addEventListener === 'function') {
            mediaQuery.addEventListener('change', applyTheme);
        } else if (typeof mediaQuery.addListener === 'function') {
            mediaQuery.addListener(applyTheme);
        }
    }

    /* 页面底部的样式表在主脚本之后解析，DOM 就绪后再同步一次高亮样式 */
    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', function () {
            syncHighlightLinks(root.getAttribute('data-theme'));
        });
    } else {
        syncHighlightLinks(root.getAttribute('data-theme'));
    }

    window.MarkSixTheme = {
        get: function () {
            return root.getAttribute('data-theme') || 'dark';
        },
        refresh: applyTheme
    };
})();
