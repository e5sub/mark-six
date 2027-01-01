import 'package:flutter/material.dart';

/// 跟随手机系统外观的亮/暗主题，无手动切换入口。
class AppTheme {
  static Brightness systemBrightness = Brightness.light;
  static bool get isDark => systemBrightness == Brightness.dark;

  static ThemeData get light => _build(Brightness.light);
  static ThemeData get dark => _build(Brightness.dark);

  static ThemeData _build(Brightness brightness) {
    final dark = brightness == Brightness.dark;
    final textColor = dark ? const Color(0xFFF1F5F9) : const Color(0xFF1F2937);
    final pageBg = dark ? const Color(0xFF0B1120) : const Color(0xFFF6F7FB);
    final surface = dark ? const Color(0xFF151E2E) : Colors.white;
    final border = dark ? const Color(0xFF334155) : const Color(0xFFE2E8F0);
    final borderStrong =
        dark ? const Color(0xFF475569) : Colors.grey.shade300;
    final accent = dark ? const Color(0xFFDC2626) : const Color(0xFFB91C1C);
    final muted = dark ? const Color(0xFF94A3B8) : const Color(0xFF6B7280);

    final scheme = ColorScheme.fromSeed(
      seedColor: const Color(0xFFB91C1C),
      brightness: brightness,
      secondary: const Color(0xFFF4B547),
    ).copyWith(
      primary: accent,
      onPrimary: Colors.white,
      secondary: const Color(0xFFF4B547),
      surface: surface,
      onSurface: textColor,
      surfaceTint: accent,
      error: const Color(0xFFE11D48),
    );

    return ThemeData(
      colorScheme: scheme,
      fontFamily: 'NotoSansSC',
      textTheme: ThemeData(brightness: brightness).textTheme.apply(
            fontFamily: 'NotoSansSC',
            displayColor: textColor,
            bodyColor: textColor,
          ),
      primaryTextTheme: ThemeData(brightness: brightness).textTheme.apply(
            fontFamily: 'NotoSansSC',
          ),
      useMaterial3: true,
      scaffoldBackgroundColor: pageBg,
      appBarTheme: AppBarTheme(
        backgroundColor: pageBg,
        foregroundColor: textColor,
        elevation: 0,
        centerTitle: true,
        titleTextStyle: TextStyle(
          fontFamily: 'NotoSansSC',
          fontSize: 17,
          fontWeight: FontWeight.w600,
          color: textColor,
        ),
      ),
      cardTheme: CardThemeData(
        color: surface,
        elevation: 0,
        shape: RoundedRectangleBorder(
          borderRadius: BorderRadius.circular(16),
          side: BorderSide(color: border),
        ),
      ),
      dividerTheme: DividerThemeData(
        color: border,
        thickness: 1,
      ),
      inputDecorationTheme: InputDecorationTheme(
        filled: true,
        fillColor: surface,
        hintStyle: TextStyle(color: muted),
        contentPadding:
            const EdgeInsets.symmetric(horizontal: 14, vertical: 12),
        border: OutlineInputBorder(
          borderRadius: BorderRadius.circular(14),
          borderSide: BorderSide(color: border),
        ),
        enabledBorder: OutlineInputBorder(
          borderRadius: BorderRadius.circular(14),
          borderSide: BorderSide(color: border),
        ),
        focusedBorder: OutlineInputBorder(
          borderRadius: BorderRadius.circular(14),
          borderSide: BorderSide(color: accent, width: 1.5),
        ),
      ),
      elevatedButtonTheme: ElevatedButtonThemeData(
        style: ElevatedButton.styleFrom(
          backgroundColor: accent,
          foregroundColor: Colors.white,
          minimumSize: const Size(0, 44),
          padding: const EdgeInsets.symmetric(horizontal: 20),
          elevation: 0,
          shape: RoundedRectangleBorder(
            borderRadius: BorderRadius.circular(12),
          ),
          textStyle: const TextStyle(
            fontFamily: 'NotoSansSC',
            fontSize: 14,
            fontWeight: FontWeight.w600,
          ),
        ),
      ),
      filledButtonTheme: FilledButtonThemeData(
        style: FilledButton.styleFrom(
          minimumSize: const Size(0, 44),
          padding: const EdgeInsets.symmetric(horizontal: 16),
          shape: RoundedRectangleBorder(
            borderRadius: BorderRadius.circular(12),
          ),
          textStyle: const TextStyle(
            fontFamily: 'NotoSansSC',
            fontSize: 13,
            fontWeight: FontWeight.w600,
          ),
        ),
      ),
      outlinedButtonTheme: OutlinedButtonThemeData(
        style: OutlinedButton.styleFrom(
          foregroundColor: textColor,
          side: BorderSide(color: borderStrong),
          minimumSize: const Size(0, 40),
          padding: const EdgeInsets.symmetric(horizontal: 16),
          shape: RoundedRectangleBorder(
            borderRadius: BorderRadius.circular(12),
          ),
          textStyle: const TextStyle(
            fontFamily: 'NotoSansSC',
            fontSize: 13,
            fontWeight: FontWeight.w600,
          ),
        ),
      ),
      textButtonTheme: TextButtonThemeData(
        style: TextButton.styleFrom(
          foregroundColor: accent,
          textStyle: const TextStyle(
            fontFamily: 'NotoSansSC',
            fontSize: 13,
            fontWeight: FontWeight.w600,
          ),
        ),
      ),
      navigationBarTheme: NavigationBarThemeData(
        backgroundColor: surface,
        indicatorColor: accent.withValues(alpha: 0.14),
        elevation: 0,
        labelTextStyle: WidgetStateProperty.resolveWith((states) {
          final selected = states.contains(WidgetState.selected);
          return TextStyle(
            fontFamily: 'NotoSansSC',
            fontSize: 11,
            fontWeight: selected ? FontWeight.w700 : FontWeight.w500,
            color: selected ? accent : muted,
          );
        }),
      ),
      navigationRailTheme: NavigationRailThemeData(
        backgroundColor: surface,
        indicatorColor: accent.withValues(alpha: 0.14),
        selectedIconTheme: IconThemeData(color: accent),
        unselectedIconTheme: IconThemeData(color: muted),
        selectedLabelTextStyle: TextStyle(
          fontFamily: 'NotoSansSC',
          fontSize: 12,
          fontWeight: FontWeight.w700,
          color: accent,
        ),
        unselectedLabelTextStyle: TextStyle(
          fontFamily: 'NotoSansSC',
          fontSize: 12,
          fontWeight: FontWeight.w500,
          color: muted,
        ),
      ),
      dialogTheme: DialogThemeData(
        backgroundColor: surface,
        shape: RoundedRectangleBorder(
          borderRadius: BorderRadius.circular(20),
        ),
      ),
      bottomSheetTheme: BottomSheetThemeData(
        backgroundColor: surface,
        modalBackgroundColor: surface,
      ),
      popupMenuTheme: PopupMenuThemeData(
        color: surface,
        textStyle: TextStyle(color: textColor),
      ),
      snackBarTheme: SnackBarThemeData(
        backgroundColor: dark ? const Color(0xFF1E293B) : const Color(0xFF1F2937),
        contentTextStyle: const TextStyle(color: Colors.white),
      ),
      switchTheme: SwitchThemeData(
        thumbColor: WidgetStateProperty.resolveWith((states) =>
            states.contains(WidgetState.selected) ? accent : null),
        trackColor: WidgetStateProperty.resolveWith((states) =>
            states.contains(WidgetState.selected)
                ? accent.withValues(alpha: 0.45)
                : null),
      ),
    );
  }
}

/// 供自定义绘制/装饰使用的语义色，随系统外观实时变化。
class AppPalette {
  static bool get isDark => AppTheme.isDark;

  static Color get pageBg =>
      isDark ? const Color(0xFF0B1120) : const Color(0xFFF6F7FB);
  static Color get surface =>
      isDark ? const Color(0xFF151E2E) : Colors.white;
  static Color get surfaceSoft =>
      isDark ? const Color(0xFF1E293B) : const Color(0xFFF7FAFC);
  static Color get surfaceAlt =>
      isDark ? const Color(0xFF1B2434) : const Color(0xFFF3F6FB);
  static Color get surfaceWarm =>
      isDark ? const Color(0xFF272016) : const Color(0xFFFFFAF0);
  static Color get border =>
      isDark ? const Color(0xFF334155) : const Color(0xFFE2E8F0);
  static Color get borderStrong =>
      isDark ? const Color(0xFF475569) : Colors.grey.shade300;

  static Color get textStrong =>
      isDark ? const Color(0xFFF1F5F9) : const Color(0xFF1F2937);
  static Color get textBody =>
      isDark ? const Color(0xFFCBD5E1) : const Color(0xFF334155);
  static Color get textMuted =>
      isDark ? const Color(0xFF94A3B8) : const Color(0xFF6B7280);
  static Color get textSubtle =>
      isDark ? const Color(0xFF64748B) : const Color(0xFF9CA3AF);
  static Color get onAccent => Colors.white;

  static Color get accent =>
      isDark ? const Color(0xFFDC2626) : const Color(0xFFB91C1C);
  static Color get accentSoft =>
      isDark ? const Color(0x26DC2626) : const Color(0x14B91C1C);
  static Color get accentBorder =>
      isDark ? const Color(0x59DC2626) : const Color(0x33B91C1C);

  static Color get blue =>
      isDark ? const Color(0xFF60A5FA) : const Color(0xFF2563EB);
  static Color get blueSoft =>
      isDark ? const Color(0x1F2563EB) : const Color(0xFFEFF6FF);
  static Color get blueBorder =>
      isDark ? const Color(0x422563EB) : const Color(0xFFBFDBFE);
  static Color get blueText =>
      isDark ? const Color(0xFF93C5FD) : const Color(0xFF1D4ED8);

  static Color get redSoft =>
      isDark ? const Color(0x26E11D48) : const Color(0xFFFFF1F2);
  static Color get redBorder =>
      isDark ? const Color(0x59E11D48) : const Color(0xFFFFC2D1);
  static Color get redText =>
      isDark ? const Color(0xFFFDA4AF) : const Color(0xFFBE123C);

  static Color get orangeSoft =>
      isDark ? const Color(0x26F97316) : const Color(0xFFFFF3E0);
  static Color get orangeText =>
      isDark ? const Color(0xFFFDBA74) : const Color(0xFFB45309);

  static Color get greenSoft =>
      isDark ? const Color(0x1F16A34A) : const Color(0xFFECFDF5);
  static Color get greenText =>
      isDark ? const Color(0xFF86EFAC) : const Color(0xFF15803D);

  static Color get goldSoft =>
      isDark ? const Color(0x29C69200) : const Color(0xFFFFF8D6);
  static Color get goldBorder =>
      isDark ? const Color(0x47C49200) : const Color(0x47C49200);
  static Color get goldText =>
      isDark ? const Color(0xFFFCD34D) : const Color(0xFF92400E);

  static Color get shadow =>
      isDark ? const Color(0x55000000) : const Color(0x14000000);
}
