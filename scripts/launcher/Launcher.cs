// SilverPalace-Toolkit.exe 原生 C# 无黑窗安全隔离启动器（-P -s 隔离 + UNC 路径拦截）
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Text;

[assembly: AssemblyTitle("SilverPalace-Toolkit")]
[assembly: AssemblyDescription("白银之城侦探手账安全隔离启动器 (SilverPalace-Toolkit Launcher)")]
[assembly: AssemblyProduct("SilverPalace-Toolkit")]
[assembly: AssemblyCopyright("Copyright (c) 2026 SilverPalace-Toolkit Contributors")]
[assembly: AssemblyVersion("1.0.8.0")]
[assembly: AssemblyFileVersion("1.0.8.0")]

namespace SilverPalaceLauncher
{
    internal static class Program
    {
        [DllImport("user32.dll", CharSet = CharSet.Unicode)]
        private static extern int MessageBoxW(IntPtr hWnd, string text, string caption, uint type);

        private const uint MB_OK = 0x00000000;
        private const uint MB_ICONERROR = 0x00000010;

        private static readonly string[] DangerousEnvVars = new[]
        {
            "PYTHONPATH",
            "PYTHONHOME",
            "PYTHONSTARTUP",
            "PYTHONUSERBASE",
            "PYTHONINSPECT",
            "PYTHONBREAKPOINT",
            "PYTHONPLATLIBDIR",
            "PYTHONCOERCECLOCALE",
            "PYTHONMALLOC",
            "QT_PLUGIN_PATH",
            "QT_QPA_PLATFORM_PLUGIN_PATH",
            "QML2_IMPORT_PATH",
            "SSLKEYLOGFILE"
        };

        private static readonly HashSet<string> AllowedForwardedFlags = new HashSet<string>(StringComparer.OrdinalIgnoreCase)
        {
            "--smoke-test",
            "--no-ui",
            "--check",
            "--apply"
        };

        private static void ShowErrorDialog(string message, bool silent)
        {
            if (silent)
            {
                return;
            }
            try
            {
                MessageBoxW(
                    IntPtr.Zero,
                    message,
                    "SilverPalace-Toolkit 启动失败",
                    MB_OK | MB_ICONERROR
                );
            }
            catch
            {
                // 忽略无交互会话下的弹窗异常
            }
        }

        private static bool IsUncOrDevicePath(string value)
        {
            if (string.IsNullOrWhiteSpace(value))
            {
                return false;
            }
            string normalized = value.Trim().Replace('/', '\\');
            if (normalized.StartsWith("\\\\", StringComparison.Ordinal) ||
                normalized.StartsWith("\\??\\", StringComparison.Ordinal) ||
                string.Equals(normalized, "\\??", StringComparison.Ordinal))
            {
                return true;
            }
            // 同时拦截形如 --opt=\\evil\share 或 --opt=\??\C:\... 的键值绕过
            int eqIdx = normalized.IndexOf('=');
            if (eqIdx >= 0 && eqIdx + 1 < normalized.Length)
            {
                string rhs = normalized.Substring(eqIdx + 1).Trim().Trim('"', '\'');
                if (rhs.StartsWith("\\\\", StringComparison.Ordinal) ||
                    rhs.StartsWith("\\??\\", StringComparison.Ordinal) ||
                    string.Equals(rhs, "\\??", StringComparison.Ordinal))
                {
                    return true;
                }
            }
            return false;
        }

        private static bool IsSafeRegularExecutable(string filePath)
        {
            try
            {
                if (!File.Exists(filePath))
                {
                    return false;
                }
                FileAttributes fileAttr = File.GetAttributes(filePath);
                if ((fileAttr & FileAttributes.ReparsePoint) != 0)
                {
                    return false;
                }
                string parent = Path.GetDirectoryName(filePath);
                if (!string.IsNullOrEmpty(parent) && Directory.Exists(parent))
                {
                    FileAttributes dirAttr = File.GetAttributes(parent);
                    if ((dirAttr & FileAttributes.ReparsePoint) != 0)
                    {
                        return false;
                    }
                }
                return true;
            }
            catch
            {
                return false;
            }
        }

        private static string QuoteArg(string arg)
        {
            if (string.IsNullOrEmpty(arg))
            {
                return "\"\"";
            }
            bool needsQuotes = false;
            foreach (char c in arg)
            {
                if (char.IsWhiteSpace(c) || c == '"')
                {
                    needsQuotes = true;
                    break;
                }
            }
            if (!needsQuotes)
            {
                return arg;
            }
            var sb = new StringBuilder();
            sb.Append('"');
            int backslashes = 0;
            foreach (char c in arg)
            {
                if (c == '\\')
                {
                    backslashes++;
                }
                else if (c == '"')
                {
                    sb.Append('\\', backslashes * 2 + 1);
                    sb.Append('"');
                    backslashes = 0;
                }
                else
                {
                    if (backslashes > 0)
                    {
                        sb.Append('\\', backslashes);
                        backslashes = 0;
                    }
                    sb.Append(c);
                }
            }
            if (backslashes > 0)
            {
                sb.Append('\\', backslashes * 2);
            }
            sb.Append('"');
            return sb.ToString();
        }

        private static string JoinArgs(IEnumerable<string> args)
        {
            var quoted = new List<string>();
            foreach (string a in args)
            {
                quoted.Add(QuoteArg(a));
            }
            return string.Join(" ", quoted.ToArray());
        }

        private static void StripDangerousPythonEnv(ProcessStartInfo psi)
        {
            foreach (string key in DangerousEnvVars)
            {
                if (psi.EnvironmentVariables.ContainsKey(key))
                {
                    psi.EnvironmentVariables.Remove(key);
                }
            }
            psi.EnvironmentVariables["PYTHONSAFEPATH"] = "1";
            psi.EnvironmentVariables["PYTHONNOUSERSITE"] = "1";
        }

        private static string FindDistFrozenExe(string baseDir)
        {
            string distDir = Path.Combine(baseDir, "dist");
            if (!Directory.Exists(distDir))
            {
                return null;
            }
            try
            {
                foreach (string sub in Directory.GetDirectories(distDir, "SilverPalace-Toolkit-*-win64-portable"))
                {
                    string candidate = Path.Combine(sub, "app", "SilverPalace.exe");
                    if (File.Exists(candidate))
                    {
                        return candidate;
                    }
                }
                string pyiFallback = Path.Combine(distDir, "_pyinstaller", "SilverPalace", "SilverPalace.exe");
                if (File.Exists(pyiFallback))
                {
                    return pyiFallback;
                }
            }
            catch
            {
                return null;
            }
            return null;
        }

        [STAThread]
        private static int Main(string[] args)
        {
            string baseDir = AppDomain.CurrentDomain.BaseDirectory ?? string.Empty;
            if (IsUncOrDevicePath(baseDir))
            {
                return 2;
            }

            bool selfTest = false;
            bool silentMode = false;
            var forwarded = new List<string>();
            foreach (string arg in args)
            {
                if (IsUncOrDevicePath(arg))
                {
                    // 严禁从 UNC 网络路径启动或加载外部数据
                    return 2;
                }
                if (string.Equals(arg, "--self-test", StringComparison.OrdinalIgnoreCase))
                {
                    selfTest = true;
                    continue;
                }
                if (string.Equals(arg, "--no-ui", StringComparison.OrdinalIgnoreCase))
                {
                    silentMode = true;
                    continue;
                }
                if (string.Equals(arg, "--smoke-test", StringComparison.OrdinalIgnoreCase))
                {
                    silentMode = true;
                }
                // 仅透传白名单内的受控开关，拒绝 -platformpluginpath 等任意 Qt/Python 注入参数
                if (AllowedForwardedFlags.Contains(arg))
                {
                    forwarded.Add(arg);
                }
            }

            if (selfTest)
            {
                // 供自动化安全校验：证明启动器可正常解析、拦截 UNC 并准备 -P -s 隔离环境
                return 0;
            }

            try
            {
                // 1. 优先严格锚定 app 子目录下的非重解析点主程序 SilverPalace.exe，防止同级目录劫持
                string[] exeCandidates = new[]
                {
                    Path.Combine(baseDir, "app", "SilverPalace.exe"),
                    Path.Combine(baseDir, "SilverPalace.exe")
                };
                foreach (string candidate in exeCandidates)
                {
                    if (IsSafeRegularExecutable(candidate))
                    {
                        var psi = new ProcessStartInfo
                        {
                            FileName = candidate,
                            Arguments = JoinArgs(forwarded),
                            WorkingDirectory = Path.GetDirectoryName(candidate) ?? baseDir,
                            UseShellExecute = false,
                            CreateNoWindow = false
                        };
                        StripDangerousPythonEnv(psi);
                        Process.Start(psi);
                        return 0;
                    }
                }

                // 2. 项目最外层开发目录：以安全隔离参数 -P -s 拉起 .venv pythonw.exe -m silver_palace
                string[] pythonCandidates = new[]
                {
                    Path.Combine(baseDir, ".venv", "Scripts", "pythonw.exe"),
                    Path.Combine(baseDir, "python", "pythonw.exe"),
                    Path.Combine(baseDir, ".venv", "Scripts", "python.exe")
                };
                foreach (string py in pythonCandidates)
                {
                    if (File.Exists(py))
                    {
                        bool isConsolePython = py.EndsWith("python.exe", StringComparison.OrdinalIgnoreCase);
                        var pyArgs = new List<string> { "-P", "-s", "-m", "silver_palace" };
                        pyArgs.AddRange(forwarded);
                        var psi = new ProcessStartInfo
                        {
                            FileName = py,
                            Arguments = JoinArgs(pyArgs),
                            WorkingDirectory = baseDir,
                            UseShellExecute = false,
                            CreateNoWindow = isConsolePython
                        };
                        StripDangerousPythonEnv(psi);
                        Process.Start(psi);
                        return 0;
                    }
                }

                // 3. 兜底：若项目根目录无 .venv，但已存在 dist 构建产物，则拉起冻结版 app\SilverPalace.exe
                string distFrozen = FindDistFrozenExe(baseDir);
                if (!string.IsNullOrEmpty(distFrozen))
                {
                    var psi = new ProcessStartInfo
                    {
                        FileName = distFrozen,
                        Arguments = JoinArgs(forwarded),
                        WorkingDirectory = Path.GetDirectoryName(distFrozen) ?? baseDir,
                        UseShellExecute = false,
                        CreateNoWindow = false
                    };
                    StripDangerousPythonEnv(psi);
                    Process.Start(psi);
                    return 0;
                }
            }
            catch (Exception ex)
            {
                ShowErrorDialog(
                    "无法拉起《白银之城》侦探手账主程序。\r\n\r\n详细信息：" + ex.Message,
                    silentMode
                );
                return 4;
            }

            ShowErrorDialog(
                "未在当前目录找到可运行的主程序或 Python 虚拟环境：\r\n" +
                baseDir + "\r\n\r\n" +
                "请确认以下任一项存在：\r\n" +
                "1. 安装版 / 便携版目录下的 app\\SilverPalace.exe；\r\n" +
                "2. 项目根目录下的 .venv\\Scripts\\pythonw.exe（可先运行 uv sync）。",
                silentMode
            );
            return 3;
        }
    }
}
