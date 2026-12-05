using System;
using System.Diagnostics;
using System.IO;
using System.Text.RegularExpressions;

internal static class NativeLauncher
{
    private static int Main(string[] args)
    {
        try
        {
            var config = File.ReadAllLines(Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "launcher.conf"));
            if (config.Length != 4 || args.Length == 0 || args[0] != config[3] ||
                !Regex.IsMatch(config[3], @"^chrome-extension://[a-p]{32}/$") ||
                !File.Exists(config[0]) || !File.Exists(config[1]) ||
                config[1].IndexOf('"') >= 0 || !Directory.Exists(config[2]))
                return 2;
            var info = new ProcessStartInfo(config[0], "-E -s -B \"" + config[1] + "\" " + args[0]);
            info.UseShellExecute = false;
            info.CreateNoWindow = true;
            info.RedirectStandardInput = true;
            info.RedirectStandardOutput = true;
            info.WorkingDirectory = Path.GetDirectoryName(config[1]);
            info.EnvironmentVariables["QUANT_DUAL_ROOT"] = config[2];
            info.EnvironmentVariables["QUANT_BROWSER_EXTENSION_ORIGIN"] = config[3];
            using (var child = Process.Start(info))
            {
                var input = Console.OpenStandardInput();
                var header = new byte[4];
                ReadExact(input, header);
                var size = BitConverter.ToUInt32(header, 0);
                if (size == 0 || size > 32768)
                {
                    child.StandardInput.Close();
                    return 2;
                }
                var frame = new byte[size];
                ReadExact(input, frame);
                var pipe = child.StandardInput.BaseStream;
                pipe.Write(header, 0, header.Length);
                pipe.Write(frame, 0, frame.Length);
                pipe.Flush();
                child.StandardInput.Close();
                var output = Console.OpenStandardOutput();
                child.StandardOutput.BaseStream.CopyTo(output);
                output.Flush();
                child.WaitForExit();
                return child.ExitCode;
            }
        }
        catch
        {
            return 3;
        }
    }

    private static void ReadExact(Stream input, byte[] buffer)
    {
        int offset = 0;
        while (offset < buffer.Length)
        {
            int count = input.Read(buffer, offset, buffer.Length - offset);
            if (count == 0) throw new EndOfStreamException();
            offset += count;
        }
    }
}
